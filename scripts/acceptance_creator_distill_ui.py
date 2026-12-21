#!/usr/bin/env python3
"""博主/文章蒸馏 UI 真浏览器验收（本地 dev：Vite :5173 + API :9100）。

覆盖：
1. 关注列表（视频轨）——打开已完成的报告、重新蒸馏进入预览、改抽样数量、
   关闭「自动补转录」、启动新 run、看进度、完成报告、导出 Markdown；
2. 文章蒸馏页（文章轨）——作者列表、搜索、打开预览、启动新 run、进度、报告、导出。

全程用真实鼠标/键盘事件驱动，不改 Vue 内部状态；只额外 fetch 后端 run 详情用于核对。
console/pageerror/5xx 必须为零（存量 UI-14 历史头像 422 单独归类并保留原始记录）。
证据写入 ACCEPTANCE_EVIDENCE_DIR。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = os.environ.get(
    "ACCEPTANCE_CHROME",
    "/home/ztb/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome",
)
if not Path(CHROME).exists() and Path("/usr/bin/google-chrome").exists():
    CHROME = "/usr/bin/google-chrome"

VIDEO_AUTHOR_NAME = os.environ.get("ACCEPTANCE_VIDEO_AUTHOR", "老饭骨")
ARTICLE_AUTHOR_NAME = os.environ.get("ACCEPTANCE_ARTICLE_AUTHOR", "机器之心")
RUN_TIMEOUT = int(os.environ.get("ACCEPTANCE_RUN_TIMEOUT", "1500"))
MAX_RUN_ATTEMPTS = int(os.environ.get("ACCEPTANCE_MAX_RUN_ATTEMPTS", "4"))


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _summarize_run(detail: dict) -> dict:
    report = detail.get("report") or {}
    validation = detail.get("validation") or {}
    corpus = detail.get("corpus") or {}
    started = _parse_iso(detail.get("started_at"))
    finished = _parse_iso(detail.get("finished_at"))
    elapsed = round((finished - started).total_seconds(), 1) if started and finished else None
    issues = validation.get("issues") or []
    hard = [i for i in issues if isinstance(i, dict) and i.get("level") == "hard"]
    soft = [i for i in issues if isinstance(i, dict) and i.get("level") != "hard"]
    return {
        "id": detail.get("id"),
        "track": detail.get("track"),
        "status": detail.get("status"),
        "stage": detail.get("stage"),
        "error": detail.get("error"),
        "created_at": detail.get("created_at"),
        "started_at": detail.get("started_at"),
        "finished_at": detail.get("finished_at"),
        "elapsed_seconds": elapsed,
        "contract_version": detail.get("contract_version"),
        "model": detail.get("model"),
        "usage": detail.get("usage"),
        "counts": corpus.get("counts"),
        "options": detail.get("options"),
        "report_keys": sorted(report.keys()) if isinstance(report, dict) else [],
        "pillars": len(report.get("pillars") or []) if isinstance(report, dict) else 0,
        "validation": {
            "repair_used": validation.get("repair_used"),
            "issues_total": len(issues),
            "hard": len(hard),
            "soft": len(soft),
            "codes": [i.get("code") for i in issues if isinstance(i, dict)],
        },
        "has_report": bool(report),
    }


async def _fetch_run(page, run_id: int, token: str) -> dict:
    return await page.evaluate(
        """async ({ id, token }) => {
          const headers = token ? { Authorization: 'Bearer ' + token } : {};
          const r = await fetch('/api/creator-distill/runs/' + id, { headers });
          if (!r.ok) return { error: r.status };
          return await r.json();
        }""",
        {"id": run_id, "token": token},
    )


async def _wait_run_done(page, out: Path, prefix: str, artifacts: list, report: dict,
                         timeout_s: int) -> tuple[str, list[dict]]:
    """Poll the dialog DOM until report appears or terminal error. Returns (error, snapshots)."""
    deadline = time.monotonic() + timeout_s
    started = time.monotonic()
    snapshots: list[dict] = []
    last_stage = None
    progress_shot = False
    mid_shot = False
    error_text = ""
    while time.monotonic() < deadline:
        box = page.locator(".distill-box")
        if await box.count() == 0:
            error_text = "蒸馏弹窗意外关闭"
            break
        body_text = await box.inner_text()
        if await page.locator(".distill-report-wrap").count() > 0:
            break
        if any(marker in body_text for marker in ("蒸馏失败", "报告数据缺失", "加载任务失败")):
            error_text = body_text[-1200:]
            break
        if await page.locator(".distill-progress").count() > 0:
            try:
                stage = (await page.locator(".distill-progress-stage").inner_text(timeout=3000)).strip()
                percent = (await page.locator(".distill-progress-percent").inner_text(timeout=3000)).strip()
                message = ""
                msg_loc = page.locator(".distill-progress-msg")
                if await msg_loc.count():
                    message = (await msg_loc.inner_text(timeout=3000)).strip()
            except Exception:  # noqa: BLE001 进度区在轮询间隙被终态替换，下一轮会读到报告/错误
                await asyncio.sleep(1)
                continue
            if stage != last_stage:
                snapshots.append(
                    {
                        "at_seconds": round(time.monotonic() - started, 1),
                        "stage": stage,
                        "percent": percent,
                        "message": message[:240],
                    }
                )
                last_stage = stage
            if not progress_shot:
                await page.wait_for_timeout(1200)
                path = out / f"{prefix}-04-progress.png"
                await page.screenshot(path=str(path), full_page=False)
                artifacts.append(path.name)
                progress_shot = True
            elif not mid_shot and stage in ("栏目方法论", "全局方法论"):
                path = out / f"{prefix}-05-progress-mid.png"
                await page.screenshot(path=str(path), full_page=False)
                artifacts.append(path.name)
                mid_shot = True
        await asyncio.sleep(2)
    else:
        error_text = f"等待 run 完成超时（{timeout_s}s）"
    report.setdefault("progress_snapshots", {})[prefix] = snapshots
    return error_text, snapshots


def _is_preview_response(response) -> bool:
    return (
        response.url.endswith("/api/creator-distill/preview")
        and response.request.method == "POST"
    )


async def _finish_response(expect_info) -> None:
    try:
        await (await expect_info.value).finished()
    except Exception:  # noqa: BLE001
        pass


async def _settle_preview(page) -> None:
    await page.wait_for_timeout(350)
    try:
        await page.wait_for_selector(".distill-refreshing", state="detached", timeout=5000)
    except Exception:  # noqa: BLE001
        pass


async def _ensure_video_retry_options(page) -> None:
    """重试回到预览后默认值会重置：用真实键盘/点击重新设置 5 条 + 关闭自动补转录。"""
    max_input = page.locator(".distill-max input")
    if (await max_input.input_value()) != "5":
        await max_input.click()
        await page.keyboard.press("Control+A")
        await page.keyboard.type("5")
        async with page.expect_response(_is_preview_response, timeout=20000) as pv_tab:
            await page.keyboard.press("Tab")
        await _finish_response(pv_tab)
        await _settle_preview(page)
    auto_tr = page.locator('.ui-switch[aria-label="自动补转录"]')
    if (await auto_tr.get_attribute("aria-checked")) == "true":
        async with page.expect_response(_is_preview_response, timeout=20000) as pv_tr:
            await auto_tr.click()
        await _finish_response(pv_tr)
        await _settle_preview(page)
    auto_dl = page.locator('.ui-switch[aria-label="缺视频时自动下载"]')
    if (await auto_dl.get_attribute("aria-checked")) == "true":
        async with page.expect_response(_is_preview_response, timeout=20000) as pv_dl:
            await auto_dl.click()
        await _finish_response(pv_dl)
        await _settle_preview(page)


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "http://127.0.0.1:5173").rstrip("/")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    if not password and not token:
        raise SystemExit("需要 ACCEPTANCE_PASSWORD 或 ACCEPTANCE_TOKEN")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-creator-distill-ui",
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
        "preview_requests": [],
        "artifacts": [],
    }
    artifacts: list[str] = report["artifacts"]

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
        page.on(
            "response",
            lambda r: report["known_open_defects"].append({"url": r.url, "status": r.status})
            if "/api/media/avatars/" in r.url and r.status == 422
            else None,
        )

        def on_request(req) -> None:
            if req.method == "POST" and req.url.endswith("/api/creator-distill/preview"):
                try:
                    body = json.loads(req.post_data or "{}")
                except json.JSONDecodeError:
                    body = {"_raw": req.post_data}
                report["preview_requests"].append(body)

        page.on("request", on_request)

        async def shot(name: str) -> None:
            path = out / name
            await page.screenshot(path=str(path), full_page=False)
            artifacts.append(name)

        async def scroll_modal_body(position: str) -> None:
            await page.locator(".ui-modal-body").evaluate(
                "(el, pos) => { el.scrollTop = pos === 'top' ? 0 : el.scrollHeight; }",
                position,
            )

        try:
            if password and not token:
                await page.goto(base + "/#/login", wait_until="load")
                await page.fill("input[type=password]", password)
                await page.click('button:has-text("进入工作台")')
                await page.wait_for_url("**/#/overview", timeout=20000)

            # ================= 视频轨：关注列表 =================
            await page.goto(base + "/#/followed-creators", wait_until="load")
            await page.wait_for_selector(".ui-card", timeout=25000)
            await page.wait_for_timeout(1500)
            card_count = await page.locator(".ui-card").count()
            check("关注列表渲染出卡片", card_count > 0, {"cards": card_count})

            chef = page.locator(".ui-card").filter(has_text=VIDEO_AUTHOR_NAME).first
            check(f"关注列表里找到目标博主「{VIDEO_AUTHOR_NAME}」", await chef.count() == 1)
            if await chef.count() == 0:
                await shot("video-00-missing-creator.png")
                raise RuntimeError("未找到视频轨目标博主卡片")
            distill_btn = chef.locator(".foot button").filter(has_text="查看报告")
            if await distill_btn.count() == 0:
                distill_btn = chef.locator(".foot button").filter(has_text="查看进度")
            if await distill_btn.count() == 0:
                distill_btn = chef.locator(".foot button").filter(has_text="蒸馏")
            btn_text = (await distill_btn.inner_text()).strip()
            check("目标博主卡片有蒸馏入口", await distill_btn.count() > 0, {"button": btn_text})
            await shot("video-01-followed-list.png")

            await distill_btn.click()
            await page.wait_for_selector(".distill-box", timeout=15000)
            await page.wait_for_selector(
                ".distill-report-wrap, .distill-progress, .distill-options", timeout=30000
            )

            # 最新 run 是 done 时卡片直开报告；若最新 run 失败/取消，卡片「蒸馏」进预览，
            # 再从「上次完成」里的「查看上次报告」打开已完成的报告。
            opened_via = "card_direct_report"
            if await page.locator(".distill-report-wrap").count() == 0:
                if await page.locator(".distill-options").count() > 0:
                    last_report_btn = page.locator(".distill-body button", has_text="查看上次报告")
                    check("预览里提供查看上次报告入口", await last_report_btn.count() > 0)
                    if await last_report_btn.count() == 0:
                        raise RuntimeError("卡片未直开报告，预览里也没有上次完成报告入口")
                    await last_report_btn.click()
                    await page.wait_for_selector(".distill-report-wrap", timeout=30000)
                    opened_via = "preview_last_report"
                else:
                    await shot("video-02-nonreport-state.png")
                    raise RuntimeError("打开博主弹窗后既不是报告也不是预览")
            await page.wait_for_timeout(500)
            title = (await page.locator(".distill-head-title h2").inner_text()).strip()
            report_text = await page.locator(".distill-box").inner_text()
            ev_links_before = await page.locator(".distill-report-wrap a.ev-work").count()
            check("打开已完成的视频报告", title == "蒸馏报告",
                  {"title": title, "opened_via": opened_via})
            check("报告包含校验与变更/覆盖审计/盲区", all(
                k in report_text for k in ("校验与变更", "覆盖审计", "不确定性与数据盲区")
            ))
            check("报告有可回点的证据链接", ev_links_before > 0, {"links": ev_links_before})
            await scroll_modal_body("top")
            await shot("video-02-report-before.png")

            # 重新蒸馏 → 预览
            await page.locator(".distill-foot button", has_text="重新蒸馏").click()
            await page.wait_for_selector(".distill-options", timeout=25000)
            await page.wait_for_timeout(400)
            title = (await page.locator(".distill-head-title h2").inner_text()).strip()
            preview_text = await page.locator(".distill-body").inner_text()
            check("重新蒸馏回到预览配置", title == "蒸馏该博主", {"title": title})
            check("预览显示模型已就绪", "模型已就绪" in preview_text)
            metric_nums = await page.locator(".distill-metric .distill-metric-num").all_inner_texts()
            check("预览渲染 6 个语料指标", len(metric_nums) == 6, metric_nums)
            check("预览显示上次完成记录", "上次完成" in preview_text)
            start_btn = page.locator(".distill-foot button", has_text="开始蒸馏")
            check("开始蒸馏按钮可用", await start_btn.is_enabled())

            max_input = page.locator(".distill-max input")
            check("默认抽样数量显示 15", (await max_input.input_value()) == "15",
                  await max_input.input_value())
            auto_transcribe = page.locator('.ui-switch[aria-label="自动补转录"]')
            auto_download = page.locator('.ui-switch[aria-label="缺视频时自动下载"]')
            check("自动补转录默认开启", (await auto_transcribe.get_attribute("aria-checked")) == "true")
            check("缺视频自动下载默认关闭",
                  (await auto_download.get_attribute("aria-checked")) == "false")

            # 真实键盘改抽样数量 15 -> 5
            await max_input.click()
            await page.keyboard.press("Control+A")
            await page.keyboard.type("5")
            async with page.expect_response(_is_preview_response, timeout=20000) as pv_max:
                await page.keyboard.press("Tab")
            await _finish_response(pv_max)
            await _settle_preview(page)
            check("抽样数量输入框变为 5", (await max_input.input_value()) == "5",
                  await max_input.input_value())
            last_preview = report["preview_requests"][-1] if report["preview_requests"] else {}
            check("改抽样数量后预览请求带 max_works=5",
                  (last_preview.get("options") or {}).get("max_works") == 5,
                  last_preview.get("options"))

            # 真实点击关闭自动补转录（避免进入补料等待）
            async with page.expect_response(_is_preview_response, timeout=20000) as pv_tr0:
                await auto_transcribe.click()
            await _finish_response(pv_tr0)
            await _settle_preview(page)
            check("自动补转录已关闭",
                  (await auto_transcribe.get_attribute("aria-checked")) == "false")
            last_preview = report["preview_requests"][-1] if report["preview_requests"] else {}
            check("预览请求带 auto_transcribe=false",
                  (last_preview.get("options") or {}).get("auto_transcribe") is False,
                  last_preview.get("options"))
            check("改选项后抽样数量仍为 5", (await max_input.input_value()) == "5")
            await scroll_modal_body("top")
            await shot("video-03-preview.png")

            # 启动视频 run（上游单次 empty_response 等失败时，按真实 UI「重新蒸馏」同参数重试并留痕）
            video_attempts: list[dict] = []
            video_run_id: int | None = None
            for attempt_no in range(1, MAX_RUN_ATTEMPTS + 1):
                if attempt_no > 1:
                    async with page.expect_response(_is_preview_response, timeout=25000) as pv_retry:
                        await page.locator(".distill-foot button", has_text="重新蒸馏").click()
                    await _finish_response(pv_retry)
                    await page.wait_for_selector(".distill-options", timeout=25000)
                    await _settle_preview(page)
                    await _ensure_video_retry_options(page)
                start_btn = page.locator(".distill-foot button", has_text="开始蒸馏")
                async with page.expect_response(
                    lambda r: r.url.endswith("/api/creator-distill/runs")
                    and r.request.method == "POST",
                    timeout=20000,
                ) as start_info:
                    await start_btn.click()
                start_resp = await start_info.value
                start_body = await start_resp.json()
                run_id = start_body.get("run_id")
                attempt_record: dict = {
                    "attempt": attempt_no,
                    "run_id": run_id,
                    "start_status": start_resp.status,
                    "start_response": start_body,
                }
                video_attempts.append(attempt_record)
                check(
                    "视频蒸馏启动成功并拿到 run_id" if attempt_no == 1
                    else f"视频蒸馏启动成功并拿到 run_id（第 {attempt_no} 次）",
                    200 <= start_resp.status < 300 and isinstance(run_id, int),
                    {"status": start_resp.status, "body": start_body},
                )
                if not isinstance(run_id, int):
                    raise RuntimeError(f"视频启动失败: {start_body}")
                prefix = "video" if attempt_no == 1 else f"video-attempt{attempt_no}"
                err, snaps = await _wait_run_done(
                    page, out, prefix, artifacts, report, RUN_TIMEOUT
                )
                attempt_record["stages"] = [s["stage"] for s in snaps]
                if not err:
                    video_run_id = run_id
                    break
                attempt_record["error"] = err[:800]
                await shot(
                    "video-08-run-error.png" if attempt_no == 1
                    else f"video-attempt{attempt_no}-run-error.png"
                )
                if attempt_no >= MAX_RUN_ATTEMPTS:
                    break
            video_win = next(
                (a for a in video_attempts if a["run_id"] == video_run_id),
                video_attempts[-1] if video_attempts else {},
            )
            report["target"]["video"] = {
                "author": VIDEO_AUTHOR_NAME,
                "run_id": video_run_id or video_win.get("run_id"),
                "attempts": video_attempts,
                "start_status": video_win.get("start_status"),
                "start_response": video_win.get("start_response"),
            }
            check("视频 run 看到进度并最终完成", video_run_id is not None, {
                "run_id": video_run_id,
                "attempts": [
                    {
                        "attempt": a["attempt"],
                        "run_id": a["run_id"],
                        "error": (a.get("error") or "")[:300],
                        "stages": a.get("stages"),
                    }
                    for a in video_attempts
                ],
            })
            if video_run_id is None:
                raise RuntimeError("视频 run 重试后仍未成功完成")

            await page.wait_for_selector(".distill-report-wrap", timeout=10000)
            await page.wait_for_timeout(400)
            video_detail = await _fetch_run(page, video_run_id, token)
            report["target"]["video"]["detail"] = _summarize_run(video_detail)
            report["target"]["video"]["report_keys_sample"] = sorted(
                (video_detail.get("report") or {}).keys()
            )
            vsum = report["target"]["video"]["detail"]
            check("视频 run 后端状态 done 且有报告",
                  vsum.get("status") == "done" and vsum.get("has_report"), vsum)
            check("视频报告包含全局方法论与 stats",
                  "global_playbook" in vsum.get("report_keys", [])
                  and "stats" in vsum.get("report_keys", []),
                  vsum.get("report_keys"))
            check("视频 run 校验无硬问题",
                  (vsum.get("validation") or {}).get("hard") == 0,
                  vsum.get("validation"))
            check("视频 run 有模型调用用量", bool(vsum.get("usage")), vsum.get("usage"))

            video_report_text = await page.locator(".distill-box").inner_text()
            ev_links_after = await page.locator(".distill-report-wrap a.ev-work").count()
            check("新视频报告渲染出章节与证据链接",
                  ev_links_after > 0 and "覆盖审计" in video_report_text,
                  {"links": ev_links_after})
            await scroll_modal_body("top")
            await shot("video-06-report-done.png")
            await scroll_modal_body("bottom")
            await page.wait_for_timeout(300)
            await shot("video-07-report-audit.png")

            # 导出 Markdown
            export_btn = page.locator(".distill-foot button", has_text="导出 Markdown")
            async with page.expect_download(timeout=40000) as dl_info:
                await export_btn.click()
            download = await dl_info.value
            vmd_name = download.suggested_filename
            vmd_path = out / f"creator-distill-video-{video_run_id}.md"
            await download.save_as(str(vmd_path))
            vmd_text = vmd_path.read_text(encoding="utf-8")
            artifacts.append(vmd_path.name)
            report["target"]["video"]["export"] = {
                "suggested_filename": vmd_name,
                "bytes": vmd_path.stat().st_size,
                "head": vmd_text[:200],
            }
            check("视频报告导出 Markdown 可用",
                  vmd_name == f"creator-distill-video-{video_run_id}.md"
                  and vmd_path.stat().st_size > 5000,
                  report["target"]["video"]["export"])

            # 关闭弹窗，卡片按钮刷新为新 run 报告
            await page.locator(".distill-foot button", has_text="关闭").click()
            await page.wait_for_selector(".distill-box", state="detached", timeout=10000)
            await page.wait_for_timeout(1500)
            chef = page.locator(".ui-card").filter(has_text=VIDEO_AUTHOR_NAME).first
            new_report_btn = chef.locator(".foot button", has_text="查看报告")
            btn_title = await new_report_btn.get_attribute("title") if await new_report_btn.count() else ""
            check("关闭后博主卡片按钮指向新 run 的报告",
                  await new_report_btn.count() > 0 and f"#{video_run_id}" in (btn_title or ""),
                  {"button_title": btn_title})

            # ================= 文章轨：文章蒸馏页 =================
            await page.goto(base + "/#/article-distill", wait_until="load")
            await page.wait_for_selector(".ad-table tbody tr", timeout=25000)
            await page.wait_for_timeout(1000)
            row_count = await page.locator(".ad-table tbody tr").count()
            check("文章蒸馏页渲染作者列表", row_count >= 5, {"rows": row_count})
            art_row = page.locator(".ad-table tbody tr").filter(has_text=ARTICLE_AUTHOR_NAME).first
            check(f"文章列表包含「{ARTICLE_AUTHOR_NAME}」", await art_row.count() == 1)
            row_text = await art_row.inner_text() if await art_row.count() else ""
            check("作者行显示已导入篇数与最近蒸馏",
                  "5 篇" in row_text and "#" in row_text,
                  {"row_text": row_text[:300]})
            await shot("article-01-list.png")

            # 真实输入搜索
            search_input = page.locator('input[aria-label="搜索文章作者"]')
            await search_input.click()
            await page.keyboard.type("机器", delay=40)
            await page.wait_for_function(
                "document.querySelectorAll('.ad-table tbody tr').length === 1",
                timeout=10000,
            )
            check("搜索过滤到 1 位作者", await page.locator(".ad-table tbody tr").count() == 1)
            await shot("article-02-search.png")
            await page.locator('button[aria-label="清空搜索"]').click()
            await page.wait_for_function(
                f"document.querySelectorAll('.ad-table tbody tr').length === {row_count}",
                timeout=10000,
            )
            check("清空搜索恢复全部作者",
                  await page.locator(".ad-table tbody tr").count() == row_count)

            # 机器之心 / 重新蒸馏 → 预览
            art_row = page.locator(".ad-table tbody tr").filter(has_text=ARTICLE_AUTHOR_NAME).first
            await art_row.locator("button", has_text="重新蒸馏").click()
            await page.wait_for_selector(".distill-options", timeout=30000)
            await page.wait_for_timeout(400)
            title = (await page.locator(".distill-head-title h2").inner_text()).strip()
            preview_text = await page.locator(".distill-body").inner_text()
            check("文章预览打开（蒸馏文章作者）", title == "蒸馏文章作者", {"title": title})
            check("文章预览显示模型已就绪", "模型已就绪" in preview_text)
            check("文章预览固定最新发布优先", "最新发布优先" in preview_text)
            check("文章预览不显示自动补转录/缺视频开关",
                  await page.locator('.ui-switch[aria-label="自动补转录"]').count() == 0
                  and await page.locator('.ui-switch[aria-label="缺视频时自动下载"]').count() == 0)
            art_selected = (await page.locator(".distill-metric.accent .distill-metric-num").inner_text()).strip()
            check("文章预览纳入抽样 5 篇", art_selected == "5", {"selected": art_selected})
            art_max_input = page.locator(".distill-max input")
            check("文章默认抽样数量 20", (await art_max_input.input_value()) == "20",
                  await art_max_input.input_value())
            art_start_btn = page.locator(".distill-foot button", has_text="开始蒸馏")
            check("文章开始蒸馏按钮可用", await art_start_btn.is_enabled())
            await scroll_modal_body("top")
            await shot("article-03-preview.png")

            article_attempts: list[dict] = []
            article_run_id: int | None = None
            for attempt_no in range(1, MAX_RUN_ATTEMPTS + 1):
                if attempt_no > 1:
                    async with page.expect_response(_is_preview_response, timeout=25000) as pv_retry:
                        await page.locator(".distill-foot button", has_text="重新蒸馏").click()
                    await _finish_response(pv_retry)
                    await page.wait_for_selector(".distill-options", timeout=25000)
                    await _settle_preview(page)
                art_start_btn = page.locator(".distill-foot button", has_text="开始蒸馏")
                async with page.expect_response(
                    lambda r: r.url.endswith("/api/creator-distill/runs")
                    and r.request.method == "POST",
                    timeout=20000,
                ) as art_start_info:
                    await art_start_btn.click()
                art_start_resp = await art_start_info.value
                art_start_body = await art_start_resp.json()
                run_id = art_start_body.get("run_id")
                art_attempt: dict = {
                    "attempt": attempt_no,
                    "run_id": run_id,
                    "start_status": art_start_resp.status,
                    "start_response": art_start_body,
                }
                article_attempts.append(art_attempt)
                check(
                    "文章蒸馏启动成功并拿到 run_id" if attempt_no == 1
                    else f"文章蒸馏启动成功并拿到 run_id（第 {attempt_no} 次）",
                    200 <= art_start_resp.status < 300 and isinstance(run_id, int),
                    {"status": art_start_resp.status, "body": art_start_body},
                )
                if not isinstance(run_id, int):
                    raise RuntimeError(f"文章启动失败: {art_start_body}")
                prefix = "article" if attempt_no == 1 else f"article-attempt{attempt_no}"
                err, snaps = await _wait_run_done(
                    page, out, prefix, artifacts, report, RUN_TIMEOUT
                )
                art_attempt["stages"] = [s["stage"] for s in snaps]
                if not err:
                    article_run_id = run_id
                    break
                art_attempt["error"] = err[:800]
                await shot(
                    "article-08-run-error.png" if attempt_no == 1
                    else f"article-attempt{attempt_no}-run-error.png"
                )
                if attempt_no >= MAX_RUN_ATTEMPTS:
                    break
            art_win = next(
                (a for a in article_attempts if a["run_id"] == article_run_id),
                article_attempts[-1] if article_attempts else {},
            )
            report["target"]["article"] = {
                "author": ARTICLE_AUTHOR_NAME,
                "run_id": article_run_id or art_win.get("run_id"),
                "attempts": article_attempts,
                "start_status": art_win.get("start_status"),
                "start_response": art_win.get("start_response"),
            }
            check("文章 run 看到进度并最终完成", article_run_id is not None, {
                "run_id": article_run_id,
                "attempts": [
                    {
                        "attempt": a["attempt"],
                        "run_id": a["run_id"],
                        "error": (a.get("error") or "")[:300],
                        "stages": a.get("stages"),
                    }
                    for a in article_attempts
                ],
            })
            if article_run_id is None:
                raise RuntimeError("文章 run 重试后仍未成功完成")

            await page.wait_for_selector(".distill-report-wrap", timeout=10000)
            await page.wait_for_timeout(400)
            article_detail = await _fetch_run(page, article_run_id, token)
            report["target"]["article"]["detail"] = _summarize_run(article_detail)
            report["target"]["article"]["report_keys_sample"] = sorted(
                (article_detail.get("report") or {}).keys()
            )
            asum = report["target"]["article"]["detail"]
            check("文章 run 后端状态 done 且有报告",
                  asum.get("status") == "done" and asum.get("has_report"), asum)
            check("文章报告包含语言指纹、金句库与 stats",
                  all(k in asum.get("report_keys", []) for k in
                      ("language_fingerprint", "quote_library", "stats")),
                  asum.get("report_keys"))
            check("文章 run 校验无硬问题",
                  (asum.get("validation") or {}).get("hard") == 0,
                  asum.get("validation"))
            check("文章 run 有模型调用用量", bool(asum.get("usage")), asum.get("usage"))

            art_report_text = await page.locator(".distill-box").inner_text()
            art_links = await page.locator(".distill-report-wrap a.ev-work").count()
            check("文章报告渲染出语言指纹/金句库与证据链接",
                  art_links > 0 and "语言指纹" in art_report_text and "金句库" in art_report_text,
                  {"links": art_links})
            await scroll_modal_body("top")
            await shot("article-06-report-done.png")
            await scroll_modal_body("bottom")
            await page.wait_for_timeout(300)
            await shot("article-07-report-audit.png")

            art_export_btn = page.locator(".distill-foot button", has_text="导出 Markdown")
            async with page.expect_download(timeout=40000) as art_dl_info:
                await art_export_btn.click()
            art_download = await art_dl_info.value
            amd_name = art_download.suggested_filename
            amd_path = out / f"creator-distill-article-{article_run_id}.md"
            await art_download.save_as(str(amd_path))
            amd_text = amd_path.read_text(encoding="utf-8")
            artifacts.append(amd_path.name)
            report["target"]["article"]["export"] = {
                "suggested_filename": amd_name,
                "bytes": amd_path.stat().st_size,
                "head": amd_text[:200],
            }
            check("文章报告导出 Markdown 可用",
                  amd_name == f"creator-distill-article-{article_run_id}.md"
                  and amd_path.stat().st_size > 5000,
                  report["target"]["article"]["export"])

            await page.locator(".distill-foot button", has_text="关闭").click()
            await page.wait_for_selector(".distill-box", state="detached", timeout=10000)
            await page.wait_for_timeout(1500)
            art_row = page.locator(".ad-table tbody tr").filter(has_text=ARTICLE_AUTHOR_NAME).first
            art_row_text = await art_row.inner_text() if await art_row.count() else ""
            check("关闭后文章列表显示新 run 记录",
                  f"#{article_run_id}" in art_row_text,
                  {"row_text": art_row_text[:300]})
        except Exception as exc:  # noqa: BLE001 验收失败也要落证据
            report["fatal"] = f"{type(exc).__name__}: {exc}"
            report["passed"] = False
            try:
                await shot("failure.png")
            except Exception:
                pass
        finally:
            await browser.close()

    known_4xx = len(report["known_open_defects"])
    resource_errors = [m for m in report["console_errors"] if "Failed to load resource" in m]
    attributed = resource_errors[:known_4xx] if known_4xx else []
    unexplained = [m for m in report["console_errors"] if m not in attributed]
    report["console_errors_attributed_to_known_defect"] = {
        "count": len(attributed),
        "reason": "UI-14 历史本地头像 /api/media/avatars/{id} 422（存量开放缺陷，非本次改动）",
    }
    report["blocking_console_errors"] = unexplained
    check(
        "无阻塞 console error / pageerror / API 5xx",
        not unexplained and not report["page_errors"] and not report["api_5xx"],
        {
            "blocking_console_errors": unexplained,
            "page_errors": report["page_errors"],
            "api_5xx": report["api_5xx"],
        },
    )
    if unexplained or report["page_errors"] or report["api_5xx"]:
        report["passed"] = False

    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

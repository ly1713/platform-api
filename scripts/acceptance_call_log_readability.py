#!/usr/bin/env python3
"""「AI 接入 → 调用日志」人话化的真机验收。

背景：旧版表格直接铺原始字段（时间 / Key=数字编号 / 工具=英文标识 /
参数=platform=douyin kw=None / 状态=ok / 耗时=数字），普通人看不懂一条记录
是谁干的、干了什么、成了没有。

本脚本用**真实鼠标事件**（CDP Input 域，不用 JS 改状态）在真 Chromium 上验证：
  1. 表格行给人的是中文动作名、Key 名字、成功/失败/被拒绝、人话耗时；
  2. 主行里不出现 None / platform= 这类原始串，也不出现纯数字的 Key 编号；
  3. 点一行（或「详情」）展开，能看到工具标识、原始参数、调用方、记录编号；
     失败 / 被拒绝各有一句解释；
  4. 结果筛选、Key 筛选、筛选为空时的「清除筛选」都能用；
  5. 1440px 与 390px 都不出现整页横向溢出；
  6. 控制台无 error、无 pageerror、无 5xx。

默认只读（验证当前日志里已有的记录）。带 ``ACCEPTANCE_SEED=1`` 时会先用管理员
token 通过公开 API 造几条典型记录（带名字的 Key、带关键词的搜索、失败、被拒绝、
管理员网页会话），并在结尾吊销这把临时 Key——用于开发库 / 测试环境。

用法：
    ACCEPTANCE_BASE=http://127.0.0.1:5173 ACCEPTANCE_TOKEN=... ACCEPTANCE_SEED=1 \
        ~/.venvs/platform-api/bin/python scripts/acceptance_call_log_readability.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = os.environ.get(
    "ACCEPTANCE_CHROME",
    str(Path.home() / ".cache/ms-playwright/chromium-1243/chrome-linux64/chrome"),
)

# 主行高度上限：人话两行（动作 + 参数）不该把行撑高。
MAX_COLLAPSED_ROW = 90
# 展开行高度上限：只放说明 + 事实 + 状态解释，不应占满屏。
MAX_EXPANDED_ROW = 280

RAW_MARKERS = ("None", "platform=", "kw=", "asset=", "limit=", "sort=", "status=")


def _http(base: str, method: str, path: str, token: str, body: dict | None = None):
    """用标准库打真实接口（只用于造验收数据 / 收尾，不参与页面断言）。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, raw


def _seed(base: str, token: str) -> dict:
    """造一组典型日志，返回 {key_id, key_name, raw_key}。"""
    suffix = time.strftime("%H%M%S")
    name = f"验收助手 {suffix}"
    status, created = _http(
        base, "POST", "/api/ai/keys",
        token, {"name": name, "scopes": ["read", "operate", "breakdown"]},
    )
    assert status == 200, f"创建验收 Key 失败: {status} {created}"
    key_id, raw = created["id"], created["api_key"]

    # 1) 成功、无参数
    _http(base, "GET", "/api/skills/accounts", raw)
    # 2) 成功、带人话参数（platform=douyin kw=露营 cat=None sort=latest）
    _http(base, "GET", "/api/skills/assets?platform=douyin&keyword=%E9%9C%B2%E8%90%A5&sort=latest", raw)
    # 3) 失败：不存在的素材
    _http(base, "GET", "/api/skills/assets/999999999", raw)
    # 4) 被拒绝：拿假租约回传拆解报告（素材 1 在开发库里存在；不存在就跳过）
    st, assets = _http(base, "GET", "/api/skills/assets?limit=1", raw)
    asset_id = assets[0]["asset_id"] if st == 200 and assets else None
    denied_seeded = False
    if asset_id is not None:
        st, _ = _http(
            base, "POST", f"/api/agent/breakdown/{asset_id}/report",
            raw, {"lease_token": "not-a-real-lease", "report": {}},
        )
        denied_seeded = st == 409
    # 5) 管理员网页会话（key_id 为空）
    _http(base, "GET", "/api/agent/breakdown/pending?limit=20", token)

    return {
        "key_id": key_id,
        "key_name": name,
        "raw_key": raw,
        "asset_id": asset_id,
        "denied_seeded": denied_seeded,
    }


async def _read(page, script: str, arg=None):
    return await page.evaluate(script, arg)


ROWS_INFO = """() => {
  const out = [];
  for (const tr of document.querySelectorAll('table.log-table tbody tr.clickable')) {
    const cells = [...tr.querySelectorAll('td')];
    out.push({
      text: tr.innerText.replace(/\\s+/g, ' ').trim(),
      height: Math.round(tr.getBoundingClientRect().height),
      who: (tr.querySelector('td.who') || {}).innerText || '',
      action: (tr.querySelector('td:nth-child(3) .strong') || {}).innerText || '',
      params: (tr.querySelector('td:nth-child(3) .dim') || {}).innerText || '',
      status: (tr.querySelector('.ui-badge') || {}).innerText || '',
      badgeCls: (tr.querySelector('.ui-badge') || {}).className || '',
      duration: (cells[4] || {}).innerText || '',
    });
  }
  return out;
}"""


async def main() -> int:
    base = os.environ.get("ACCEPTANCE_BASE", "").rstrip("/")
    token = os.environ.get("ACCEPTANCE_TOKEN", "")
    password = os.environ.get("ACCEPTANCE_PASSWORD", "")
    seed = os.environ.get("ACCEPTANCE_SEED", "") == "1"
    if not base or not (token or password):
        raise SystemExit("ACCEPTANCE_BASE 必填，且需 ACCEPTANCE_TOKEN 或 ACCEPTANCE_PASSWORD")

    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            f"docs/plans/evidence/{date.today().isoformat()}-call-log-readability",
        )
    )
    out.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "passed": True,
        "checks": [],
        "skipped": [],
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
        "target": {},
    }

    def check(name: str, ok: bool, detail=None) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["passed"] = False

    def skip(name: str, why: str) -> None:
        report["skipped"].append({"name": name, "why": why})

    seeded = None
    if seed:
        if not token:
            raise SystemExit("ACCEPTANCE_SEED=1 时需要 ACCEPTANCE_TOKEN（管理员）")
        seeded = _seed(base, token)
        report["target"]["seeded"] = {k: v for k, v in seeded.items() if k != "raw_key"}

    expected_version = os.environ.get("ACCEPTANCE_EXPECT_VERSION", "").strip()
    if expected_version:
        if not token:
            raise SystemExit("ACCEPTANCE_EXPECT_VERSION 需要 ACCEPTANCE_TOKEN（管理员）")
        st, info = _http(base, "GET", "/api/system/version", token)
        info = info if isinstance(info, dict) else {}
        report["target"]["version"] = info
        check(
            f"版本接口可用且 app_version = {expected_version}",
            st == 200 and info.get("app_version") == expected_version,
            [st, info.get("app_version"), info.get("git_commit")],
        )
        check(
            "数据库迁移已同步（db_in_sync=true）",
            info.get("db_in_sync") is True,
            [info.get("db_revision"), info.get("db_head"), info.get("db_in_sync")],
        )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        context = await browser.new_context(viewport={"width": 1440, "height": 900})
        if token:
            # 在页面任何脚本之前把 token 写进 localStorage：否则先落到 /#/login
            # 时应用外壳会以未登录状态请求接口，刷一排 401 控制台报错。
            await context.add_init_script(
                f"try {{ localStorage.setItem('token', {json.dumps(token)}); }} catch (e) {{}}"
            )
            # EventSource（/api/events/stream）带不了 Authorization 头，只能靠会话
            # Cookie。正常走登录页时后端会种下它；token 注入模式要自己补上，
            # 否则 SSE 401 会一直重连、刷满控制台报错。
            await context.add_cookies(
                [{"name": "xsai_session", "value": token, "url": base}]
            )
        page = await context.new_page()
        page.on(
            "console",
            lambda m: report["console_errors"].append(m.text) if m.type == "error" else None,
        )
        page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
        page.on(
            "response",
            lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
            if r.status >= 500
            else None,
        )

        try:
            if token:
                await page.goto(base + "/#/ai", wait_until="domcontentloaded")
            else:
                await page.goto(base + "/#/login", wait_until="domcontentloaded")
                await page.fill("input[type=password]", password)
                await page.click('button:has-text("进入工作台")')
                await page.wait_for_url("**/#/overview", timeout=20000)
                await page.goto(base + "/#/ai", wait_until="domcontentloaded")
            await page.wait_for_timeout(600)
            # 真实鼠标点「调用日志」页签。
            await page.locator("button.ui-tab", has_text="调用日志").first.click()
            await page.wait_for_selector("table.log-table tbody tr.clickable", timeout=20000)
            await page.wait_for_timeout(600)

            # ---------- A. 折叠态：人话行 ----------
            rows = await _read(page, ROWS_INFO)
            report["target"]["collapsed"] = [
                {k: r[k] for k in ("who", "action", "params", "status", "duration", "height")}
                for r in rows[:12]
            ]
            check("调用日志渲染出行", len(rows) > 0, len(rows))
            check(
                f"折叠态每行 ≤ {MAX_COLLAPSED_ROW}px",
                all(r["height"] <= MAX_COLLAPSED_ROW for r in rows),
                max((r["height"] for r in rows), default=0),
            )
            check(
                "结果列全是中文结果（成功/失败/被拒绝），不是 ok/error/denied",
                all(r["status"] in ("成功", "失败", "被拒绝") for r in rows),
                sorted({r["status"] for r in rows}),
            )
            check(
                "「谁在调」不是裸数字 Key 编号",
                all(r["who"] and not r["who"].strip().isdigit() for r in rows),
                sorted({r["who"] for r in rows}),
            )
            check(
                "主行参数没有 None 或 key=value 原始串",
                all(not any(m in r["params"] for m in RAW_MARKERS) for r in rows),
                sorted({r["params"] for r in rows if any(m in r["params"] for m in RAW_MARKERS)}),
            )
            check(
                "耗时是人话（毫秒 / 秒 / 不到 1 毫秒）",
                all(("毫秒" in r["duration"]) or ("秒" in r["duration"]) for r in rows),
                sorted({r["duration"] for r in rows}),
            )

            if seeded:
                seeded_rows = [r for r in rows if seeded["key_name"] in r["who"]]
                check("带名字的 Key 在日志里显示名字", len(seeded_rows) >= 3, len(seeded_rows))
                check(
                    "能看到「查看账号列表」这种中文动作名",
                    any(r["action"] == "查看账号列表" for r in seeded_rows),
                    sorted({r["action"] for r in seeded_rows}),
                )
                check(
                    "参数翻成人话：平台：抖音 · 关键词：露营 · 排序：最新入库",
                    any(r["params"] == "平台：抖音 · 关键词：露营 · 排序：最新入库" for r in seeded_rows),
                    sorted({r["params"] for r in seeded_rows}),
                )
                check(
                    "素材编号显示成「素材 #999999999」",
                    any(r["params"] == "素材 #999999999" for r in seeded_rows),
                    sorted({r["params"] for r in seeded_rows}),
                )
                check(
                    "失败记录显示「失败」",
                    any(r["status"] == "失败" and r["action"] == "查看素材详情" for r in seeded_rows),
                    [r["status"] for r in seeded_rows],
                )
                if seeded["denied_seeded"]:
                    check(
                        "被拒绝记录显示「被拒绝」",
                        any(r["status"] == "被拒绝" for r in seeded_rows),
                        [r["status"] for r in seeded_rows],
                    )
                else:
                    skip("被拒绝记录显示「被拒绝」", "没有可用的素材来造一条 denied 记录")
                check(
                    "管理员网页会话显示成「管理员网页会话」",
                    any(r["who"] == "管理员网页会话" and r["action"] == "查看待拆解素材" for r in rows),
                    sorted({r["who"] for r in rows}),
                )
                check(
                    "管理员会话的参数翻成「条数：20」",
                    any(r["who"] == "管理员网页会话" and r["params"] == "条数：20" for r in rows),
                    [r["params"] for r in rows if r["who"] == "管理员网页会话"],
                )
            else:
                skip("带名字的 Key / 种子记录断言", "只读模式未造数据")
            await page.screenshot(path=str(out / "log-collapsed.png"), full_page=True)

            # ---------- B. 展开一条：细节收在详情里 ----------
            target_idx = -1
            for i, r in enumerate(rows):
                if (
                    seeded
                    and seeded["key_name"] in r["who"]
                    and r["action"] == "搜索素材库"
                    and "关键词：露营" in r["params"]
                ):
                    target_idx = i
                    break
            if target_idx < 0:
                target_idx = 0
            # 点整行（真实鼠标点「做了什么」那一格），验证点行也能展开。
            row_loc = page.locator("table.log-table tbody tr.clickable").nth(target_idx)
            box = await row_loc.locator("td").nth(2).bounding_box()
            assert box
            await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + min(12, box["height"] / 2))
            await page.wait_for_timeout(500)

            detail = await _read(
                page,
                """() => {
                  const tr = document.querySelector('tr.detail-row');
                  if (!tr) return null;
                  const facts = [...tr.querySelectorAll('.log-facts > div')].map((d) => ({
                    k: (d.querySelector('dt') || {}).innerText || '',
                    v: (d.querySelector('dd') || {}).innerText || '',
                  }));
                  const rect = tr.getBoundingClientRect();
                  const de = document.documentElement;
                  return {
                    text: tr.innerText.replace(/\\s+/g, ' ').trim(),
                    facts,
                    summary: (tr.querySelector('.log-summary') || {}).innerText || '',
                    note: (tr.querySelector('.log-note') || {}).innerText || '',
                    height: Math.round(rect.height),
                    docOverflowX: de.scrollWidth - de.clientWidth,
                    detailOverflowX: (() => {
                      const d = tr.querySelector('.log-detail');
                      return d ? Math.round(d.scrollWidth - d.clientWidth) : 0;
                    })(),
                  };
                }""",
            )
            report["target"]["expanded"] = detail
            check("点行能展开详情", bool(detail), detail is not None)
            if detail:
                facts = {f["k"]: f["v"] for f in detail["facts"]}
                check(
                    f"展开行 ≤ {MAX_EXPANDED_ROW}px 且不超过视口三分之一",
                    detail["height"] <= MAX_EXPANDED_ROW and detail["height"] * 3 <= 900,
                    detail["height"],
                )
                check(
                    "展开区没有横向溢出",
                    detail["docOverflowX"] <= 1 and detail["detailOverflowX"] <= 1,
                    detail["docOverflowX"],
                )
                check(
                    "展开区列出工具标识 / 原始参数 / 调用方 / 记录编号",
                    all(k in facts for k in ("工具标识", "原始参数", "调用方", "记录编号")),
                    sorted(facts),
                )
                if seeded and target_idx >= 0 and any(
                    seeded["key_name"] in r["who"] for r in rows[target_idx:target_idx + 1]
                ):
                    check(
                        "原始参数原样保留（含 cat=None），排错的人还能查",
                        facts.get("原始参数") == "platform=douyin kw=露营 cat=None sort=latest",
                        facts.get("原始参数"),
                    )
                    check(
                        "工具标识仍是原始英文（search_assets）",
                        facts.get("工具标识") == "search_assets",
                        facts.get("工具标识"),
                    )
                    check(
                        "动作说明取自后端清单",
                        "搜索素材库内容及其加工状态" in detail["summary"],
                        detail["summary"],
                    )
                    check(
                        "调用方写全名字 + 编号 + 前缀",
                        seeded["key_name"] in facts.get("调用方", "")
                        and f"编号 #{seeded['key_id']}" in facts.get("调用方", ""),
                        facts.get("调用方"),
                    )
            await page.screenshot(path=str(out / "log-expanded.png"), full_page=True)

            # 再点一次收起
            await row_loc.locator('button:has-text("收起")').click()
            await page.wait_for_timeout(300)
            detail_gone = await page.locator("tr.detail-row").count()
            check("再点收起，详情行消失", detail_gone == 0, detail_gone)

            # ---------- C. 失败 / 被拒绝行的解释 ----------
            all_rows = await _read(page, ROWS_INFO)
            for status_label, action_name in (("失败", "查看素材详情"), ("被拒绝", "回传拆解报告")):
                idx = next(
                    (
                        i
                        for i, r in enumerate(all_rows)
                        if r["status"] == status_label
                        and (not seeded or seeded["key_name"] in r["who"])
                        and (seeded is None or r["action"] == action_name)
                    ),
                    -1,
                )
                if idx < 0:
                    idx = next((i for i, r in enumerate(all_rows) if r["status"] == status_label), -1)
                if idx < 0:
                    skip(f"{status_label}记录有解释", f"当前日志里没有{status_label}记录")
                    continue
                await page.locator("table.log-table tbody tr.clickable").nth(idx).locator(
                    'button:has-text("详情")'
                ).click()
                await page.wait_for_timeout(400)
                note = await _read(
                    page,
                    "() => (document.querySelector('tr.detail-row .log-note') || {}).innerText || ''",
                )
                report["target"][f"note_{status_label}"] = note
                check(f"{status_label}记录展开有一句解释", note.startswith(status_label + "："), note)
                await page.locator("table.log-table tbody tr.clickable").nth(idx).locator(
                    'button:has-text("收起")'
                ).click()
                await page.wait_for_timeout(200)

            # ---------- D. 筛选 ----------
            total = len(all_rows)
            badge_before = await page.locator(".log-total").inner_text()

            async def pick_option(select_index: int, option_text: str):
                sel = page.locator(".log-filters .el-select").nth(select_index)
                await sel.locator(".el-select__wrapper").click()
                await page.wait_for_timeout(350)
                opt = page.locator(".el-select-dropdown__item:visible", has_text=option_text).first
                await opt.click()
                await page.wait_for_timeout(450)

            # 种子模式优先挑「失败」；只读模式（NAS 等）从现有日志里挑一个有子集的结果，
            # 没有子集可筛就跳过，不假设生产日志一定含失败记录。
            status_counts: dict[str, int] = {}
            for r in all_rows:
                status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
            candidates = [st for st, n in status_counts.items() if 0 < n < total]
            filter_status = "失败" if seeded and "失败" in candidates else (
                candidates[0] if candidates else None
            )
            if filter_status:
                await pick_option(0, filter_status)
                filtered = await _read(page, ROWS_INFO)
                badge_failed = await page.locator(".log-total").inner_text()
                report["target"]["filter_status"] = {
                    "status": filter_status,
                    "rows": len(filtered),
                    "badge": badge_failed,
                    "statuses": sorted({r["status"] for r in filtered}),
                }
                check(
                    f"按结果={filter_status}筛选：只剩{filter_status}记录",
                    len(filtered) > 0
                    and all(r["status"] == filter_status for r in filtered)
                    and len(filtered) < total,
                    [len(filtered), total],
                )
                check(
                    "筛选后计数写成「共 N 条（全部 M 条）」",
                    "全部" in badge_failed and badge_before != badge_failed,
                    [badge_before, badge_failed],
                )
                await page.screenshot(path=str(out / "log-filtered.png"), full_page=True)

                # 再叠加一个在该结果下必然为空的 Key → 落到空态。
                # 从现有行里挑一个没有该结果记录的 Key（验收种子 Key 自己带一条失败调用，不能选它）；
                # 找不到就跳过空态断言，不硬挑一个可能真有该结果记录的 Key。
                failed_who = {r["who"] for r in filtered}
                empty_key = next((r["who"] for r in all_rows if r["who"] not in failed_who), None)
                if empty_key:
                    await pick_option(1, empty_key)
                    empty_text = await _read(
                        page, "() => (document.querySelector('.ui-empty') || {}).innerText || ''"
                    )
                    report["target"]["empty_filtered"] = empty_text
                    check(
                        "筛选为空时给出空态说明和「清除筛选」",
                        "没有符合筛选条件的记录" in empty_text and "清除筛选" in empty_text,
                        empty_text[:120],
                    )
                    await page.locator('.ui-empty button:has-text("清除筛选")').click()
                    await page.wait_for_timeout(500)
                    restored = await _read(page, ROWS_INFO)
                    badge_restored = await page.locator(".log-total").inner_text()
                    check(
                        "点「清除筛选」恢复全部记录",
                        len(restored) == total and "全部" not in badge_restored,
                        [len(restored), total, badge_restored],
                    )
                else:
                    report.setdefault("skipped", []).append(
                        {"name": "筛选为空的空态断言", "why": "当前日志里找不到没有该结果的 Key"}
                    )
                    # 没走空态时结果筛选还开着，先用下拉框清除按钮清掉再测 Key 筛选。
                    status_sel = page.locator(".log-filters .el-select").nth(0)
                    await status_sel.locator(".el-select__wrapper").hover()
                    await page.wait_for_timeout(200)
                    await status_sel.locator(".el-select__clear").click()
                    await page.wait_for_timeout(500)
            else:
                skip("按结果筛选：只剩所选结果", "当前日志只有一个结果或没有记录，无法筛出子集")
                skip("筛选为空时给出空态说明和「清除筛选」", "未应用结果筛选")
                await page.screenshot(path=str(out / "log-filtered.png"), full_page=True)

            # 按 Key 筛选：优先用验收种子 Key，只读模式下取当前日志里出现最多的一把 Key。
            who_counts: dict[str, int] = {}
            for r in all_rows:
                who_counts[r["who"]] = who_counts.get(r["who"], 0) + 1
            filter_key = seeded["key_name"] if seeded else max(who_counts, key=who_counts.get)
            await pick_option(1, filter_key)
            by_key = await _read(page, ROWS_INFO)
            report["target"]["filter_key"] = {
                "key": filter_key,
                "rows": len(by_key),
                "who": sorted({r["who"] for r in by_key}),
            }
            check(
                "按 Key 筛选：只剩这把 Key 的记录",
                len(by_key) > 0
                and all(filter_key == r["who"] for r in by_key)
                and len(by_key) == who_counts[filter_key],
                [len(by_key), who_counts[filter_key], sorted({r["who"] for r in by_key})],
            )
            # 用下拉框自带的清除按钮清掉 Key 筛选（真实 hover + 点击）。
            sel = page.locator(".log-filters .el-select").nth(1)
            await sel.locator(".el-select__wrapper").hover()
            await page.wait_for_timeout(200)
            await sel.locator(".el-select__clear").click()
            await page.wait_for_timeout(500)
            cleared = await _read(page, ROWS_INFO)
            check("点下拉框的清除按钮也能恢复", len(cleared) == total, [len(cleared), total])

            # ---------- E. 390px 窄屏 ----------
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.wait_for_timeout(700)
            narrow = await _read(
                page,
                """() => {
                  const de = document.documentElement;
                  const wrap = document.querySelector('.ui-table-scroll');
                  return {
                    docOverflowX: de.scrollWidth - de.clientWidth,
                    tableScrolls: wrap ? wrap.scrollWidth > wrap.clientWidth : null,
                    leadVisible: !!document.querySelector('.log-lead'),
                  };
                }""",
            )
            report["target"]["narrow"] = narrow
            check("390px 下整页没有横向溢出", narrow["docOverflowX"] <= 1, narrow)
            check("390px 下表格在自己的容器里横向滚动", narrow["tableScrolls"] is True, narrow)

            # 窄屏下展开一条，确认展开区自身不溢出。
            row = page.locator("table.log-table tbody tr.clickable").first
            await row.locator('button:has-text("详情")').scroll_into_view_if_needed()
            await page.wait_for_timeout(300)
            await row.locator('button:has-text("详情")').click()
            await page.wait_for_timeout(500)
            narrow_detail = await _read(
                page,
                """() => {
                  const tr = document.querySelector('tr.detail-row');
                  const de = document.documentElement;
                  if (!tr) return null;
                  const d = tr.querySelector('.log-detail');
                  return {
                    docOverflowX: de.scrollWidth - de.clientWidth,
                    detailOverflowX: d ? Math.round(d.scrollWidth - d.clientWidth) : null,
                    height: Math.round(tr.getBoundingClientRect().height),
                  };
                }""",
            )
            report["target"]["narrow_detail"] = narrow_detail
            check(
                "390px 下展开详情不横向溢出",
                bool(narrow_detail)
                and narrow_detail["docOverflowX"] <= 1
                and (narrow_detail["detailOverflowX"] or 0) <= 1,
                narrow_detail,
            )
            await page.screenshot(path=str(out / "log-narrow-390.png"), full_page=True)

        except Exception as exc:  # noqa: BLE001 中途失败也要留下原因，不能只看到 Timeout
            report["error"] = f"{type(exc).__name__}: {exc}"
            report["passed"] = False
            raise
        finally:
            # 中途抛异常也要吊销临时 Key 并落盘，别留下还能用的 Key。
            if seeded and "seeded_key_revoked" not in report["target"]:
                st, _ = _http(base, "DELETE", f"/api/ai/keys/{seeded['key_id']}", token)
                report["target"]["seeded_key_revoked"] = st == 200
            if report["console_errors"] or report["page_errors"] or report["api_5xx"]:
                report["passed"] = False
            (out / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            await browser.close()

    # 收尾：吊销验收用的临时 Key（日志保留供排查；只读模式什么都不动）。
    # 正常路径在这里吊销；中途抛异常时 finally 里已经吊销过（见 seeded_key_revoked）。
    report["passed"] = bool(report["passed"]) and not (
        report["console_errors"] or report["page_errors"] or report["api_5xx"]
    )
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    total = len(report["checks"])
    ok = sum(1 for c in report["checks"] if c["ok"])
    print(f"\n{'=' * 60}")
    for c in report["checks"]:
        print(f"{'PASS' if c['ok'] else 'FAIL'} {c['name']}")
        if not c["ok"]:
            print(f"     {json.dumps(c['detail'], ensure_ascii=False)[:300]}")
    for s in report["skipped"]:
        print(f"SKIP {s['name']} — {s['why']}")
    print(f"{'=' * 60}")
    print(
        f"{ok}/{total} 通过 · console_errors={len(report['console_errors'])} "
        f"page_errors={len(report['page_errors'])} api_5xx={len(report['api_5xx'])}"
    )
    print(f"证据：{out.resolve()}/report.json")
    print("ACCEPTANCE_RESULT=" + ("PASS" if report["passed"] else "FAIL"))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

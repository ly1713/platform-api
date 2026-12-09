#!/usr/bin/env python3
"""MCP 端到端验收：真建采集任务 → 真跑 worker → 用 MCP 把结果拿回来。

与 ``acceptance_mcp_keyword_search.py`` 的分工：
- 那个脚本证明「试搜（不落库）能拿到结果」；
- 这个脚本证明「已经采集入库的内容，MCP 也能拿到」——也就是补掉的 CRAWL-04
  那条：``search_assets`` 是内连接，``to_candidate=false`` 的内容它一条都看不见。

刻意用 ``to_candidate=false``：不建素材、不下载视频，验收不该拉几个 G。
这也正是原缺陷最典型的场景。

用法：
    python scripts/acceptance_mcp_crawled_contents.py \
        --url http://192.168.2.4:9101/mcp --key sk-xxx --wait 300
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time


def _attr(obj, camel: str, snake: str):
    val = getattr(obj, camel, None)
    return val if val is not None else getattr(obj, snake, None)


def _payload(result) -> dict:
    sc = _attr(result, "structuredContent", "structured_content")
    if isinstance(sc, dict):
        return sc
    for block in getattr(result, "content", []) or []:
        try:
            payload = json.loads(getattr(block, "text", ""))
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def _payload_list(result) -> list:
    """取返回里的**列表**。

    ``list_crawl_runs`` 返回裸 list，MCP SDK 会把每个元素转成**独立的内容块**——
    于是"取第一个块当成整体"只会拿到其中一条记录，看起来像"只有一条"或干脆解析
    不到（踩过：run 明明跑完了，这里读出空列表）。所以把所有块都收进来。
    """
    sc = _attr(result, "structuredContent", "structured_content")
    if isinstance(sc, list):
        return sc
    if isinstance(sc, dict):
        return sc.get("items") or []
    out: list = []
    for block in getattr(result, "content", []) or []:
        try:
            payload = json.loads(getattr(block, "text", ""))
        except (TypeError, ValueError):
            continue
        if isinstance(payload, list):
            out.extend(payload)
        elif isinstance(payload, dict):
            # 有 items 的当信封拆开；没有 items 的 dict 本身就是**一条记录**
            # （`list_crawl_runs` 返回裸 list，SDK 一个元素一个内容块）。早先这里
            # 只认 items，于是一条运行记录被整块丢掉，看起来像"跑了但没记录"。
            out.extend(payload["items"] if isinstance(payload.get("items"), list) else [payload])
    return out


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--platform", default="bilibili")
    ap.add_argument("--keyword", default="露营")
    ap.add_argument("--limit", type=int, default=5, help="单次采集条数")
    ap.add_argument("--wait", type=int, default=420, help="等 worker 最长秒数")
    ap.add_argument(
        "--drain-cmd",
        default="",
        help=(
            "入队后立刻执行的 shell 命令，用来把这条 crawl 任务消化掉。"
            "不传就纯等正式 worker。"
            "NAS 上需要它：worker_concurrency=2 被两条长转录占满，"
            "`crawl` 优先级再高也没有空槽去领。"
        ),
    )
    ap.add_argument("--json-out", default="")
    ap.add_argument("--keep", action="store_true", help="验收后不删任务，便于排查")
    args = ap.parse_args()

    from mcp import ClientSession
    from mcp.client import streamable_http as _shttp

    report: dict = {"url": args.url, "checks": [], "passed": True, "steps": []}

    def check(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"check": name, "ok": ok, "detail": detail})
        if not ok:
            report["passed"] = False

    @contextlib.asynccontextmanager
    async def _transport():
        headers = {"Authorization": f"Bearer {args.key}"}
        if hasattr(_shttp, "streamablehttp_client"):
            async with _shttp.streamablehttp_client(args.url, headers=headers) as streams:
                yield streams[0], streams[1]
        else:
            client = _shttp.create_mcp_http_client(headers=headers)
            async with client:
                async with _shttp.streamable_http_client(args.url, http_client=client) as streams:
                    yield streams[0], streams[1]

    task_id = 0
    try:
        async with _transport() as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()

                # ---- 1. 真建任务（to_candidate=false：不下载）
                res = await session.call_tool(
                    "create_crawl_task",
                    {
                        "platform": args.platform,
                        "keyword": args.keyword,
                        "limit_per_run": args.limit,
                        "to_candidate": False,
                        "comment_mode": "off",
                        "enabled": False,  # 不让调度器自己再跑一遍
                    },
                )
                created = _payload(res)
                # 服务端返回的是 `task_id`（见 /api/skills/crawl-tasks），不是 `id`。
                task_id = created.get("task_id") or created.get("id") or 0
                report["task_id"] = task_id
                check("建任务成功", task_id > 0, json.dumps(created, ensure_ascii=False)[:300])
                if not task_id:
                    raise SystemExit(1)

                # ---- 2. 真跑
                res = await session.call_tool("run_crawl_task", {"task_id": task_id})
                run = _payload(res)
                job_id = run.get("job_id") or 0
                report["job_id"] = job_id
                check("任务入队成功", job_id > 0, json.dumps(run, ensure_ascii=False)[:300])

                if args.drain_cmd:
                    import subprocess

                    drain = subprocess.run(
                        args.drain_cmd, shell=True, capture_output=True, text=True, timeout=600
                    )
                    report["drain"] = {
                        "rc": drain.returncode,
                        "out": drain.stdout[-800:],
                        "err": drain.stderr[-800:],
                    }
                    check(
                        "定向 worker 消化了这条任务",
                        "DONE" in (drain.stdout or ""),
                        (drain.stdout + drain.stderr)[-400:],
                    )

                # ---- 3. 等 worker 干完
                deadline = time.time() + args.wait
                run_row: dict = {}
                while time.time() < deadline:
                    res = await session.call_tool(
                        "list_crawl_runs", {"task_id": task_id, "limit": 5}
                    )
                    rows = _payload_list(res)
                    rows = [x for x in rows if x.get("job_id") == job_id] or rows
                    if rows:
                        run_row = rows[0]
                        report["steps"].append(
                            {
                                "t": int(time.time() - (deadline - args.wait)),
                                "status": run_row.get("status"),
                                "fetched": run_row.get("fetched"),
                                "added": run_row.get("added"),
                            }
                        )
                        if run_row.get("status") in ("success", "done", "failed", "error"):
                            break
                    await asyncio.sleep(10)
                report["run"] = run_row
                check(
                    "采集运行完成（不是超时/失败）",
                    run_row.get("status") in ("success", "done"),
                    json.dumps(run_row, ensure_ascii=False)[:400],
                )
                fetched = run_row.get("fetched") or 0
                added = run_row.get("added") or 0
                report["fetched"] = fetched
                report["added"] = added
                check("确实抓到了内容（fetched>0）", fetched > 0, f"fetched={fetched}")
                check("确实入库了内容（added>0）", added > 0, f"added={added}")

                # ---- 4. 关键一步：用 MCP 把入库的内容拿回来
                res = await session.call_tool(
                    "list_crawled_contents", {"task_id": task_id, "limit": 20}
                )
                got = _payload(res)
                items = got.get("items") or []
                report["contents_count"] = got.get("count")
                report["contents_total"] = got.get("total")
                report["contents_titles"] = [i.get("title") for i in items][:10]
                check(
                    "list_crawled_contents 拿回了入库内容",
                    len(items) > 0,
                    f"count={got.get('count')} 期望={added}",
                )
                check(
                    "拿回的条数与 added 一致",
                    len(items) == added,
                    f"items={len(items)} added={added}",
                )
                check(
                    "条目带真实标题与链接",
                    all(i.get("title") for i in items) and all(i.get("url") for i in items),
                    json.dumps(items[:1], ensure_ascii=False)[:300],
                )
                check(
                    "条目确实没有素材行（正是原缺陷场景）",
                    all(i.get("has_asset") is False for i in items),
                    f"has_asset={[i.get('has_asset') for i in items]}",
                )
                check(
                    "条目带互动指标（播放/点赞读得到）",
                    any((i.get("play") or 0) > 0 for i in items),
                    f"plays={[i.get('play') for i in items][:6]}",
                )

                # ---- 5. 对照组：search_assets 在这个任务上应该看不见（原缺陷）
                res = await session.call_tool(
                    "search_assets", {"platform": args.platform, "limit": 50}
                )
                assets = _payload(res)
                ids = {a.get("content_id") for a in (assets.get("items") or [])}
                mine = {i.get("content_id") for i in items}
                overlap = ids & mine
                report["search_assets_overlap"] = len(overlap)
                report["search_assets_count"] = assets.get("count")
                check(
                    "对照：search_assets 看不到这些内容（证明补位必要）",
                    len(overlap) == 0,
                    f"search_assets total={assets.get('count')} 交集={len(overlap)}",
                )

                # ---- 6. 收工：删掉任务
                if not args.keep:
                    await session.call_tool(
                        "delete_crawl_task", {"task_id": task_id, "confirm": True}
                    )
    finally:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as fh:
                json.dump(report, fh, ensure_ascii=False, indent=2)

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

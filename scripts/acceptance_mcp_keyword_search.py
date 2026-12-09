#!/usr/bin/env python3
"""MCP 端验收：Agent 能不能**真的拿到**平台搜索结果。

为什么要这个脚本
----------------
2026-12-09 用户问「这个搜索接口 MCP 是否可以调用呢」，真机核实结论是**不能**：
MCP 上唯一沾边的 ``search_assets`` 是 ``media_asset JOIN content_item`` 的内连接，
搜的是素材库，不是平台。实测 ``create_crawl_task(to_candidate=false)`` 跑完
``fetched=3 / added=3``，``search_assets`` 却返回 ``count=0``。

所以这个脚本不测「工具存在」「鉴权通过」——那两件事 ``/api/skills/*`` 的测试早已
覆盖。它只测一件事：**走真实 MCP 协议调 tools/call，返回值里有没有真标题、真链接**。
拿不到就是红，不管 HTTP 层多绿。

为什么直连 MCP 而不打 REST
--------------------------
MCP 是独立的一段：工具注册漏了、路径写错、``_get`` 拼错参数，REST 全绿而这层照样
拿不到东西。Claude Code / Codex 接入时走的就是这条协议。

用法：
    python scripts/acceptance_mcp_keyword_search.py \
        --url http://192.168.x.x:9101/mcp --key sk-xxx --platform bilibili \
        --keyword 露营

只读：不建采集任务、不落库、不下载。（``list_crawled_contents`` 那条读的是库里
已有数据，也不会写。）
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys


def _attr(obj, camel: str, snake: str):
    """SDK 不同版本一个用驼峰属性、一个用蛇形，两个都试。"""
    val = getattr(obj, camel, None)
    return val if val is not None else getattr(obj, snake, None)


def _titles(result) -> list[str]:
    """从 tools/call 的返回里把条目捞出来。

    MCP SDK 会把工具返回的 dict 塞进 ``structuredContent``；不同版本也可能只留
    文本内容。两条都读，免得脚本因为 SDK 版本变化假红。
    """
    sc = _attr(result, "structuredContent", "structured_content")
    if isinstance(sc, dict):
        return [i.get("title", "") for i in sc.get("items") or []]
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", "")
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and "items" in payload:
            return [i.get("title", "") for i in payload["items"]]
    return []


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


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="例如 http://127.0.0.1:9101/mcp")
    ap.add_argument("--key", required=True, help="sk- 开头的 API Key（需要 read scope）")
    ap.add_argument("--platform", default="bilibili")
    ap.add_argument("--keyword", default="露营")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--json-out", default="", help="把结论写成 JSON 供证据归档")
    args = ap.parse_args()

    from mcp import ClientSession

    # MCP SDK 2.x 改了客户端传输的 API：`streamablehttp_client(url, headers=...)`
    # 变成 `streamable_http_client(url, http_client=...)`，且只吐两条流（原来三条）。
    # 两个都支持，免得脚本因为 SDK 版本变化假红。
    from mcp.client import streamable_http as _shttp

    report: dict = {"url": args.url, "checks": [], "passed": True}

    def check(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"check": name, "ok": ok, "detail": detail})
        if not ok:
            report["passed"] = False

    headers = {"Authorization": f"Bearer {args.key}"}

    @contextlib.asynccontextmanager
    async def _transport():
        if hasattr(_shttp, "streamablehttp_client"):  # mcp 1.x
            async with _shttp.streamablehttp_client(args.url, headers=headers) as streams:
                yield streams[0], streams[1]
        else:  # mcp 2.x
            client = _shttp.create_mcp_http_client(headers=headers)
            async with client:
                async with _shttp.streamable_http_client(args.url, http_client=client) as streams:
                    yield streams[0], streams[1]

    async with _transport() as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()

            tools = {t.name for t in (await session.list_tools()).tools}
            check("MCP 上注册了 search_platform", "search_platform" in tools)
            check("MCP 上注册了 list_crawled_contents", "list_crawled_contents" in tools)
            report["tool_count"] = len(tools)

            # ---- 1. 试搜：必须真的把条目交回来
            res = await session.call_tool(
                "search_platform",
                {"platform": args.platform, "keyword": args.keyword, "limit": args.limit},
            )
            report["search_is_error"] = bool(_attr(res, "isError", "is_error"))
            body = _payload(res)
            titles = _titles(res)
            report["search_count"] = body.get("count")
            report["search_titles"] = titles[:10]
            report["search_raw"] = json.dumps(body, ensure_ascii=False)[:1500]

            check("试搜没有报错", not report["search_is_error"],
                  json.dumps(body, ensure_ascii=False)[:300] if report["search_is_error"] else "")
            check("试搜返回了条目（count>0）", (body.get("count") or 0) > 0,
                  f"count={body.get('count')!r} 关键词={args.keyword!r}")
            check("条目里有真实标题", any(t.strip() for t in titles),
                  f"titles={titles[:5]}")
            urls = [i.get("url") for i in (body.get("items") or [])]
            check("条目里有真实链接", any(u and u.startswith("http") for u in urls),
                  f"urls={urls[:3]}")

            # ---- 2. 已采集内容列表：这条读库，允许空库，但必须能调通且不报错
            res2 = await session.call_tool(
                "list_crawled_contents",
                {"platform": args.platform, "limit": 10},
            )
            body2 = _payload(res2)
            report["contents_is_error"] = bool(_attr(res2, "isError", "is_error"))
            report["contents_count"] = body2.get("count")
            check("内容列表调用没有报错", not report["contents_is_error"],
                  json.dumps(body2, ensure_ascii=False)[:300] if report["contents_is_error"] else "")
            check("内容列表返回了结构（含 items 键）", "items" in body2,
                  f"keys={sorted(body2)[:8]}")

            # ---- 3. 试搜必须纯读：调完再查一次内容列表，条数不该涨
            res3 = await session.call_tool(
                "list_crawled_contents", {"platform": args.platform, "limit": 1}
            )
            body3 = _payload(res3)
            report["contents_total_after"] = body3.get("total")
            # 两边都是 None 时这条会无意义地"通过"（v1.0.32 上就是这样：工具不存在，
            # 调用报错，total 全 None）。所以先要求这条真的能读到 total。
            check("试搜没有偷偷落库（total 前后一致且可读）",
                  body3.get("total") is not None
                  and body3.get("total") == body2.get("total"),
                  f"before={body2.get('total')} after={body3.get('total')}")

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

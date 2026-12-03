#!/usr/bin/env python3
"""端到端验收：**Gemini 式接入**能否拿到视频数据 → 做爆款拆解 → 落成文档。

为什么必须有这一份
------------------
前面几轮验收都只证明「某一段能用」：`/mcp` 能鉴权、OAuth 能换令牌、拆解 API
能用 curl 调通。但用户要的是**一整条链**：

    Gemini（只会填 Server URL + OAuth）→ 拿到视频数据（点赞/评论/转录）
    → 据这些数据做爆款拆解 → 把结果落成文档

每一段单独绿、合起来断的情况这里已经出现过一次：远程通道按「是不是 POST」一刀
切拦写，把 `claim_breakdown` / `submit_breakdown_report` 也拦了，于是「远程 +
外置拆解」这条设计好的组合在 Docker/NAS 上整体不可用——而单段测试全绿。

所以本脚本：
1. 起一个**真的 uvicorn 进程**（不是 TestClient），真 HTTP、真 lifespan、真 DB；
2. 起一个**真的 MCP 客户端**（`mcp` SDK 的 `streamable_http_client` +
   `OAuthClientProvider`），不用 curl 冒充。Gemini 就是标准 MCP 客户端，
   它踩的坑只有真客户端会踩；
3. OAuth 全程走协议：401 → 发现元数据 → 动态注册 → `/authorize` → 同意页
   由脚本模拟管理员登录后点「同意」→ `/token` 换令牌；
4. 只通过 MCP 工具（不改数据库、不调内部函数）完成拆解，最后断言**文档真的
   能取出来**。

用法::

    .venv/bin/python scripts/acceptance_gemini_chain.py
    # 证据落到 docs/plans/evidence/<date>-gemini-chain/
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PASSWORD = "accept-chain-2026"
SCOPES = "read breakdown operate"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, timeout: float = 90.0) -> None:
    import httpx

    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            if httpx.get(url, timeout=2.0).status_code < 500:
                return
        except Exception as exc:  # noqa: BLE001 - 还没起好
            last = exc
        time.sleep(0.3)
    raise RuntimeError(f"服务未在 {timeout}s 内就绪：{url} 最后错误 {last}")


def _seed(work: Path) -> tuple[int, dict]:
    """往验收库里塞一条「已经转录 + 已做视频理解」的素材（拆解的前置条件）。

    **直接写库，不走 API**：这一段要验的是「拆解链能不能走通」，不是「怎么采集」。
    采集/转录/视频理解各有自己的验收（且要真账号），把它们塞进这条链只会让失败
    原因不可分辨。这里造的是拆解需要的**最小真实输入**：转录全文 + L3 理解 +
    互动指标 + 一批真实评论，全部按生产表结构落库。
    """
    os.environ.setdefault("PLATFORM_CREDENTIAL_ENC_KEY", "")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import Base
    from app.models import (
        Comment,
        ContentItem,
        ContentMetricSnapshot,
        MediaAsset,
        Transcript,
        VideoUnderstanding,
        ViralBreakdown,
    )

    engine = create_engine(f"sqlite:///{work / 'platform.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()
    try:
        content = ContentItem(
            account_id=1,
            platform="douyin",
            external_id="accept-chain-001",
            content_type="video",
            title="3 个让老板主动加薪的沟通话术",
            author_name="职场老张",
            author_id="accept-author",
            url="https://www.douyin.com/video/accept-chain-001",
            duration_sec=42,
            auto_category="knowledge",
            published_at=datetime(2026, 11, 20, 19, 30, 0),
        )
        db.add(content)
        db.flush()
        asset = MediaAsset(
            content_id=content.id,
            relative_path=f"douyin/{content.id}",
            video_file="v.mp4",
            download_status="done",
        )
        db.add(asset)
        db.flush()
        transcript_text = (
            "你有没有发现，干得最多的人反而最不敢提加薪。"
            "第一个话术：不要说我辛苦了，要说这个季度我把交付周期从两周压到五天。"
            "第二个话术：把涨薪变成一个双方都划算的账，说我带来的收入增量是多少。"
            "第三个话术：给老板一个台阶，说如果这次预算紧，我们希望定个三个月后的复查点。"
            "记住，谈钱不伤感情，含糊才伤感情。"
        )
        db.add(
            Transcript(
                asset_id=asset.id,
                language="zh",
                model="base",
                segments=[
                    {"start": 0.0, "end": 4.0, "text": "你有没有发现，干得最多的人反而最不敢提加薪"},
                    {"start": 4.0, "end": 17.0, "text": "第一个话术：不要说我辛苦了，要说这个季度我把交付周期从两周压到五天"},
                    {"start": 17.0, "end": 30.0, "text": "第二个话术：把涨薪变成一个双方都划算的账"},
                    {"start": 30.0, "end": 42.0, "text": "第三个话术：给老板一个台阶，定个三个月后的复查点"},
                ],
                full_text=transcript_text,
            )
        )
        db.add(
            VideoUnderstanding(
                asset_id=asset.id,
                category="knowledge",
                summary="口播讲三条加薪沟通话术，全程正面中景，字幕强化关键句",
                dimensions={"visual": "正面中景口播，白墙背景", "pace": "三段式，每段约 13 秒"},
                timeline=[
                    {"t": 0, "event": "反常识开场提问"},
                    {"t": 4, "event": "话术一：量化成果"},
                    {"t": 17, "event": "话术二：算共赢账"},
                    {"t": 30, "event": "话术三：给台阶+复查点"},
                ],
                status="done",
                model="base",
                evidence_class="words",
            )
        )
        db.add(
            ContentMetricSnapshot(
                content_id=content.id,
                play=1_284_000,
                like=96_400,
                comment=8_120,
                favorite=21_300,
                share=15_700,
                captured_at=datetime.utcnow(),
            )
        )
        comments = [
            ("这个第三条真的救命，我上次就是没给台阶谈崩了", 12800),
            ("求一份可以直接抄的话术模板", 9400),
            ("我按第一条说了，老板说下周聊，有用", 6100),
            ("说得好，但我们公司根本不看数据", 3800),
            ("打工人收藏了，明天就用", 2950),
        ]
        for i, (text, likes) in enumerate(comments):
            db.add(
                Comment(
                    content_id=content.id,
                    platform="douyin",
                    comment_id=f"c{i}",
                    nickname=f"用户{i}",
                    content=text,
                    like_count=likes,
                    created_at=datetime.utcnow() - timedelta(hours=i),
                )
            )
        # 外部执行器模式 + 一条待处理记录：模拟「用户点了拆解，等着外部 agent 接」。
        db.add(ViralBreakdown(asset_id=asset.id, status="pending"))
        db.commit()
        return asset.id, {"content_id": content.id, "transcript_chars": len(transcript_text)}
    finally:
        db.close()
        engine.dispose()


async def _run_mcp_chain(base: str, api_key: str, asset_id: int, report: dict) -> None:
    """真 MCP 客户端 + 真 OAuth，只通过工具完成「取数 → 拆解 → 出文档」。"""
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth import OAuthClientMetadata, OAuthToken

    def step(name: str, ok: bool, detail: str = "", **extra) -> None:
        report["steps"].append({"step": name, "ok": ok, "detail": detail, **extra})
        if not ok:
            report["passed"] = False

    class _MemoryStorage:
        """把 OAuth 令牌/注册信息存在内存里（真实客户端会存盘，语义一样）。"""

        def __init__(self):
            self.tokens: OAuthToken | None = None
            self.client_info = None

        async def get_tokens(self):
            return self.tokens

        async def set_tokens(self, tokens):
            self.tokens = tokens

        async def get_client_info(self):
            return self.client_info

        async def set_client_info(self, client_info):
            self.client_info = client_info

    storage = _MemoryStorage()
    consent_result: dict = {}

    async def redirect_handler(url: str) -> None:
        """客户端把「人去授权」的 URL 交给我们。这里模拟管理员在浏览器里走完。

        真实 Gemini 是把 URL 弹给用户、用户在自己的浏览器里点同意；我们这里用
        httpx 代劳：登录 → POST 同意页 → 从落地页 HTML 里取回调 URL 上的 code。
        """
        consent_result["authorize_url"] = url
        # state 由 SDK 生成并校验（`compare_digest`），**必须原样带回来**：
        # 真实浏览器会把它跟着 code 一起回给回调地址，我们这里代劳。漏了它
        # SDK 会报 `State parameter mismatch: None != ...`，看起来像服务端丢了
        # 参数，实际是回调侧没回传。
        consent_result["state"] = parse_qs(urlsplit(url).query).get("state", [""])[0]
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as hc:
            # 管理员登录，拿会话 token（同意页要求已登录）
            r = await hc.post(f"{base}/api/auth/login", json={"password": PASSWORD})
            r.raise_for_status()
            admin = r.json()["token"]

            r = await hc.get(url, follow_redirects=False)
            loc = r.headers.get("location", "")
            if "/oauth/consent" not in loc:
                raise RuntimeError(f"/authorize 没有导到同意页：{r.status_code} {loc}")
            ticket = loc.split("t=")[1]

            r = await hc.post(
                f"{base}/oauth/consent?t={ticket}",
                headers={"Authorization": f"Bearer {admin}"},
                data={"t": ticket, "decision": "approve", "api_key_id": str(report["_key_id"])},
            )
            r.raise_for_status()
            m = re.search(r"code=([A-Za-z0-9_\-]+)", r.text)
            if not m:
                raise RuntimeError(f"同意页没给出 code：{r.text[:300]}")
            consent_result["code"] = m.group(1)

    async def callback_handler():
        from mcp.shared.auth import AuthorizationCodeResult

        return AuthorizationCodeResult(code=consent_result["code"], state=consent_result.get("state"))

    auth = __import__("mcp.client.auth", fromlist=["OAuthClientProvider"]).OAuthClientProvider(
        server_url=f"{base}/mcp",
        client_metadata=OAuthClientMetadata(
            client_name="Gemini (acceptance)",
            redirect_uris=["http://localhost:7777/callback"],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="client_secret_post",
            scope=SCOPES,
        ),
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )

    def text_of(result) -> str:
        parts = []
        for block in getattr(result, "content", []) or []:
            parts.append(getattr(block, "text", "") or "")
        return "\n".join(parts)

    def json_of(result):
        raw = text_of(result)
        try:
            return json.loads(raw)
        except ValueError:
            return None

    # SDK 2.x 的 ``streamable_http_client`` 没有 ``auth=``，认证要挂在它内部用的
    # httpx 客户端上。``create_mcp_http_client`` 给出带 MCP 默认超时的那个客户端，
    # 我们把 OAuth provider 作为 ``auth`` 传给它——这正是真实客户端的接法。
    from mcp.client.streamable_http import create_mcp_http_client

    #
    # 必须用真正的 ``async with`` 嵌套（不能手动 ``__aenter__``）：SDK 内部用
    # anyio 的 TaskGroup，必须在**同一个任务**里进出，手动进出会得到
    # ``Attempted to exit cancel scope in a different task than it was entered in``。
    http_client = create_mcp_http_client(auth=auth)
    async with http_client:
        async with streamable_http_client(f"{base}/mcp", http_client=http_client) as (read, write):
            await _drive_session(read, write, asset_id, report, step, json_of, text_of)


async def _drive_session(read, write, asset_id, report, step, json_of, text_of) -> None:
    """实际调用工具的那一段，单独抽出来只为让上面的连接管理看得清。"""
    from mcp import ClientSession

    async with ClientSession(read, write) as session:
        init = await session.initialize()
        tools = await session.list_tools()
        names = [t.name for t in tools.tools]
        step(
            "MCP 握手（OAuth）",
            init.server_info.name == "xsai-platform",
            f"{init.server_info.name}, {len(names)} tools",
        )

        # ---- 1. 数据：素材搜索 / 详情 / 评论 / 转录 ----
        r = await session.call_tool("search_assets", {"keyword": "加薪", "limit": 5})
        data = json_of(r) or {}
        step("拿到素材列表", data.get("count", 0) >= 1, f"count={data.get('count')}")

        r = await session.call_tool("get_asset_detail", {"asset_id": asset_id})
        detail = json_of(r) or {}
        metrics = detail.get("metrics") or detail.get("latest_metrics") or {}
        step(
            "拿到视频数据（互动指标）",
            bool(metrics) and not r.is_error,
            f"keys={sorted(metrics)[:8]}" if metrics else text_of(r)[:200],
        )

        r = await session.call_tool("get_asset_comments", {"asset_id": asset_id, "limit": 10})
        cdata = json_of(r) or {}
        items = cdata.get("items") if isinstance(cdata, dict) else None
        step("拿到评论", bool(items), f"{len(items or [])} 条，首条={((items or [{}])[0].get('content') or '')[:24]}")

        r = await session.call_tool("get_transcript", {"asset_id": asset_id})
        tdata = json_of(r) or {}
        step("拿到转录", bool((tdata.get("full_text") or "").strip()), f"{(tdata.get('full_text') or '')[:24]}...")

        # ---- 2. 拆解：待办 → 料包 → 认领 → 回传 ----
        r = await session.call_tool("list_pending_breakdowns", {"limit": 10})
        pdata = json_of(r) or {}
        step("看到待拆解任务", pdata.get("count", 0) >= 1, f"count={pdata.get('count')}")

        r = await session.call_tool("get_breakdown_packet", {"asset_id": asset_id})
        packet = json_of(r) or {}
        step(
            "取到料包（规则+料）",
            bool(packet.get("rules")) and bool(packet.get("comments")),
            f"contract={packet.get('contract_version')}, keys={sorted(packet)[:8]}",
        )

        r = await session.call_tool("claim_breakdown", {"asset_id": asset_id, "agent_name": "gemini-acceptance"})
        claimed = json_of(r) or {}
        lease = claimed.get("lease_token") or ""
        step("认领成功（远程通道写操作必须可用）", bool(lease), f"lease={'有' if lease else text_of(r)[:200]}")

        # 报告数字刻意**不**采信外部：metrics 由后端算，这里只给定性字段。
        breakdown_report = {
            "verdict": "反常识开场 + 三段可抄话术，把抽象议题变成可执行清单，评论区直接求模板",
            "score": 91,
            "hook": {"hook_type": "反常识否定", "why": "开场用「干得最多反而最不敢提」制造身份认同"},
            "structure": [
                {"segment": "0-4s", "role": "钩子", "summary": "反常识提问建立共鸣"},
                {"segment": "4-17s", "role": "干货一", "summary": "量化成果，把苦劳换成数字"},
                {"segment": "17-30s", "role": "干货二", "summary": "算共赢账，讲收入增量"},
                {"segment": "30-42s", "role": "干货三+CTA", "summary": "给台阶并约定复查点"},
            ],
            "comment_insights": {
                "top_themes": ["求可抄模板", "验证有效", "质疑公司不看数据"],
                "questions": ["有没有现成的话术模板"],
            },
            "hook_matches": [{"criterion": "hook", "evidence": "开场即反常识提问"}],
        }
        r = await session.call_tool(
            "submit_breakdown_report",
            {
                "asset_id": asset_id,
                "lease_token": lease,
                "report": breakdown_report,
                "model": "gemini-2.5-pro",
            },
        )
        sub = json_of(r) or {}
        step(
            "回传拆解报告",
            (not r.is_error) and sub.get("status") in (None, "done", "ok"),
            f"isError={r.is_error} {text_of(r)[:200]}",
        )

        r = await session.call_tool("get_breakdown", {"asset_id": asset_id})
        got = json_of(r) or {}
        step(
            "报告可读回（含 produced_by）",
            got.get("status") == "done" and "external" in (got.get("produced_by") or ""),
            f"status={got.get('status')} produced_by={got.get('produced_by')} score={got.get('score')}",
        )

        # ---- 3. 文档：把互动数据 + 拆解结论 + 评论依据落成 markdown ----
        # 这里刻意用 ``breakdown`` 而不是 ``md``：``md`` 只导「标题/摘要/标签/转录」，
        # 那是作品档案，**没有拆解结论也没有互动数据**。用户要的「根据这些数据做拆解、
        # 再落成文档」如果导 ``md``，最后一公里是断的——文档里看不到任何一个数字。
        r = await session.call_tool("export_assets", {"asset_ids": [asset_id], "format": "breakdown"})
        doc = json_of(r) or {}
        content = doc.get("content") or ""
        exported = doc.get("exported") or []
        # 断言三件事同时成立，缺一条就不算「落到文档」：
        #   1. 有互动数据的真实数字（不是「未知」占位）；
        #   2. 有拆解结论原文；
        #   3. 有评论依据。
        has_metrics = "1,284,000" in content or "1284000" in content
        has_verdict = bool(got.get("verdict")) and got["verdict"] in content
        has_comments = "热门评论" in content
        step(
            "落成文档（breakdown：数据+结论+评论）",
            bool(exported) and has_metrics and has_verdict and has_comments and len(content) > 400,
            f"{len(content)} 字符 exported={len(exported)} 数据={has_metrics} "
            f"结论={has_verdict} 评论={has_comments} isError={r.is_error} "
            # 失败时把原文带出来：转发层把后端 422 的 detail 压成一句话，
            # 不打印原文就只能看到「0 字符」，排查要重跑一遍才知道错在哪。
            f"原文={text_of(r)[:300]!r}",
        )
        report["document"] = {
            "format": doc.get("format"),
            "content": content,
            "skipped": doc.get("skipped") or [],
            "breakdown": got,
            "packet_contract": packet.get("contract_version"),
        }


def main() -> int:
    out = Path(
        os.environ.get(
            "ACCEPTANCE_EVIDENCE_DIR",
            str(ROOT / "docs/plans/evidence" / f"{datetime.now():%Y-%m-%d}-gemini-chain"),
        )
    )
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="xsai-gemini-chain-"))
    port = _free_port()
    base = f"http://127.0.0.1:{port}"

    report: dict = {"passed": True, "base": base, "steps": [], "errors": []}

    # 先建库 + 塞素材，再起服务：服务的 init_db 会因为 alembic_version 存在而跳过建表。
    asset_id, seed_meta = _seed(work)
    report["seed"] = seed_meta

    env = {
        **os.environ,
        "PLATFORM_DATABASE_URL": f"sqlite:///{work / 'platform.db'}",
        "PLATFORM_DATA_DIR": str(work / "data"),
        "PLATFORM_ADMIN_PASSWORD": PASSWORD,
        "PLATFORM_MCP_REMOTE_ENABLED": "true",
        "PLATFORM_MCP_OAUTH_ENABLED": "true",
        "PLATFORM_MCP_OAUTH_PUBLIC_BASE": base,
        "PLATFORM_MCP_ALLOWED_HOSTS": "127.0.0.1",
        # 关键：**不**开远程写权限。本链要证明的正是「拆解在远程写关闭时依然可用」。
        "PLATFORM_MCP_REMOTE_ALLOW_OPERATE": "false",
        "PLATFORM_SERVE_FRONTEND": "false",
        "PLATFORM_ACCOUNT_CHECK_INTERVAL": "0",
        "PLATFORM_SUBSCRIPTION_SCAN_INTERVAL": "0",
    }
    env.pop("PLATFORM_CREDENTIAL_ENC_KEY", None)
    (work / "data").mkdir(parents=True, exist_ok=True)

    log = (work / "backend.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_http(f"{base}/api/auth/status")

        import httpx

        with httpx.Client(base_url=base, timeout=30.0) as c:
            r = c.post("/api/auth/setup", json={"password": PASSWORD})
            if r.status_code != 200:
                r = c.post("/api/auth/login", json={"password": PASSWORD})
            r.raise_for_status()
            admin = r.json()["token"]

            # 切到「外部执行器」走真实 API（用户在前端点开关走的就是这条），
            # 不直接写库：否则验的是我们自己造的旁路，不是产品的真实状态。
            r = c.put(
                "/api/system/breakdown-settings",
                headers={"Authorization": f"Bearer {admin}"},
                json={"executor": "external"},
            )
            r.raise_for_status()
            report["executor"] = r.json().get("executor") or "external"

            r = c.post(
                "/api/ai/keys",
                headers={"Authorization": f"Bearer {admin}"},
                json={"name": "gemini-acceptance", "scopes": ["read", "breakdown"]},
            )
            r.raise_for_status()
            key = r.json()
            report["_key_id"] = key["id"]
            report["key_scopes"] = key["scopes"]

        asyncio.run(_run_mcp_chain(base, key["api_key"], asset_id, report))
    except Exception as exc:  # noqa: BLE001 - 验收失败要留下现场
        report["passed"] = False
        report["errors"].append(f"{type(exc).__name__}: {exc}")
        report["traceback"] = __import__("traceback").format_exc()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()

    # 证据落盘
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    doc = report.get("document") or {}
    if doc.get("content"):
        (out / "exported-document.md").write_text(doc["content"], encoding="utf-8")
    if doc.get("breakdown"):
        (out / "breakdown-report.json").write_text(
            json.dumps(doc["breakdown"], ensure_ascii=False, indent=2), encoding="utf-8"
        )
    with (work / "backend.log").open() as f:
        (out / "backend.log").write_text(f.read(), encoding="utf-8")

    # 人读摘要
    print(f"\n{'=' * 70}")
    for s in report["steps"]:
        mark = "PASS" if s["ok"] else "FAIL"
        print(f"[{mark}] {s['step']}  {s.get('detail', '')}")
    for e in report["errors"]:
        print(f"[ERROR] {e}")
    print(f"{'=' * 70}")
    print(f"证据目录: {out}")
    print(f"总体: {'PASS' if report['passed'] else 'FAIL'}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

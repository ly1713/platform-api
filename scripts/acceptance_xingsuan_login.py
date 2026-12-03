#!/usr/bin/env python3
"""星算账号登录接入的本机真实浏览器验收。

后端跑在隔离临时库上，星算站点 API 用一个本地假站点顶替（真的那份要账号密码，
仓库里不该有）。验收的是**平台自己**的行为：表单、错误回显、验证码就地补输、
成功后的模型导入与自动分配、密码不出现在任何出站请求里。

用法：
    python3 scripts/acceptance_xingsuan_login.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont  # noqa: F401 - 假中转站用它读画面

ROOT = Path(__file__).resolve().parent.parent
CHROME = os.environ.get(
    "ACCEPTANCE_CHROME",
    "/home/ztb/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome",
)
PASSWORD = "accept-pass-1"
XS_EMAIL = "accept@example.test"
XS_PASSWORD = "xs-account-pass-9f3a"
CAPTCHA_CODE = "ab12"
# 权威余额（分）：123456 分 = ¥1234.56，界面上必须显示成这个数。
BALANCE_CENTS = 123456


def _captcha_png_data_url() -> str:
    """造一张真 PNG 验证码图。

    星算的验证码接口下发的是 ``data:image/png;base64,...``，客户端会校验非空；
    这里给一张 96×36 的棋盘图，既不依赖外部资源，也足够在截图上肉眼确认渲染成功。
    """
    width, height = 96, 36
    rows = []
    for y in range(height):
        row = bytearray([0])  # 每行的 filter type
        for x in range(width):
            dark = ((x // 8) + (y // 8)) % 2 == 0 or x in (0, width - 1) or y in (0, height - 1)
            row.extend((20, 20, 20) if dark else (245, 245, 240))
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode()


CAPTCHA_IMAGE = _captcha_png_data_url()


# 假星算站点：把 login / group-models / api-key material 三条契约按真实形态回放。
# 第一次登录强制走 NEED_CAPTCHA，用来验「就地补输验证码」这条分支。
_STATE = {"fail_count": 0, "captcha_used": False}
_MODELS = [
    {"public_model_id": "qwen3.8-flash", "capabilities": ["text", "streaming", "vision", "video_input"]},
    {"public_model_id": "deepseek-v4.1-flash", "capabilities": ["text", "streaming", "tools"]},
    {"public_model_id": "kimi-k3", "capabilities": ["text", "vision"]},
]


# 中转站：`api.xsai5.xyz/v1` 的替身。探测会真的打进来，所以它必须真的「看图」。
# 否则能力探测全绿这件事本身毫无意义——那也是假绿。
_RELAY_KEY = "xsai_local_accept_KEY"
_BG_NAMES = {(220, 30, 30): "red", (30, 60, 220): "blue", (30, 170, 80): "green"}
# 探针视频就是这 3 秒、这 3 种底色，按时间顺序播放。
_FONT = None


def _font():
    global _FONT
    if _FONT is None:
        _FONT = ImageFont.load_default(size=96)
    return _FONT


def _nearest_bg(rgb: tuple[int, int, int]) -> str:
    return min(
        _BG_NAMES,
        key=lambda c: (c[0] - rgb[0]) ** 2 + (c[1] - rgb[1]) ** 2 + (c[2] - rgb[2]) ** 2,
    )


def _binarize(box):
    """按**本图底色**做相对二值化，放大到统一尺寸便于比较。

    阈值必须跟着底色走：绿底的绝对亮度和白字很接近，写死一个阈值会把整格
    判成白（实测就是这条把 4 个字全读成了 BBBB）。
    """
    grey = box.convert("L")
    bg = grey.getpixel((1, 1))
    threshold = bg + 60 if bg < 190 else bg - 60
    return grey.point(lambda v: 255 if v > threshold else 0)


def _ink_boxes(binary) -> list[tuple[int, int, int, int]]:
    """按墨迹列切出每个字形。

    不能用固定步长：探针用的是比例字体（I 宽 25、W 宽 91），等宽切格必然错位。
    """
    width, height = binary.size
    pixels = binary.load()
    columns = [any(pixels[x, y] for y in range(height)) for x in range(width)]
    runs: list[tuple[int, int]] = []
    start = None
    for x, inked in enumerate(columns):
        if inked and start is None:
            start = x
        elif not inked and start is not None:
            runs.append((start, x))
            start = None
    if start is not None:
        runs.append((start, width))
    boxes = []
    for left, right in runs:
        rows = [y for y in range(height) if any(pixels[x, y] for x in range(left, right))]
        boxes.append((left, rows[0], right, rows[-1] + 1))
    return boxes


def _signature(binary, box) -> bytes:
    return binary.crop(box).resize((28, 36), Image.LANCZOS).tobytes()


def _glyph_atlas() -> dict[str, bytes]:
    """用探针同一款字体、同一字号渲染全部合法字符，做精确模板匹配。

    这不是「假装认得」，是真的把画面内容读出来。为什么不用 tesseract：
    它在 5/S、6/G、9/Q 上误判（实测 40 次错 8 次），会把好的探针判成失败。
    """
    atlas: dict[str, bytes] = {}
    for char in "ABCDEFGHJKLMNPQRSTUVWXYZ23456789":
        canvas = Image.new("RGB", (640, 360), (220, 30, 30))
        ImageDraw.Draw(canvas).text((212, 128), char, font=_font(), fill=(255, 255, 255))
        binary = _binarize(canvas)
        atlas[char] = _signature(binary, _ink_boxes(binary)[0])
    return atlas


_ATLAS: dict[str, bytes] | None = None


def _read_token(image) -> str:
    """读出画面里的字符；切不出 4 格就返回空串（让探针如实记失败）。"""
    global _ATLAS
    if _ATLAS is None:
        _ATLAS = _glyph_atlas()
    binary = _binarize(image)
    boxes = _ink_boxes(binary)
    if len(boxes) != 4:
        return ""
    out = ""
    for box in boxes:
        sig = _signature(binary, box)
        out += min(_ATLAS, key=lambda c: sum(abs(a - b) for a, b in zip(sig, _ATLAS[c])))
    return out


def _read_image_color(payload: bytes) -> str | None:
    image = Image.open(BytesIO(payload))
    rgb = image.convert("RGB").resize((1, 1), Image.LANCZOS).getpixel((0, 0))
    return _BG_NAMES.get(_nearest_bg(rgb))


def _read_video(video_b64: str) -> tuple[list[str], str | None]:
    """抽出视频时间轴上的三种底色，并读出画面文字。

    真的解码视频（ffmpeg 抽帧 + PIL 取样 + 模板匹配），所以「模型看到的内容」
    与探针写进去的内容必须一致才会通过——和真实模型面对的是同一个判据。
    """
    data = base64.b64decode(video_b64)
    work = Path(tempfile.mkdtemp(prefix="fake-relay-"))
    src = work / "in.mp4"
    src.write_bytes(data)
    frames = work / "f"
    frames.mkdir()
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
         "-vf", "fps=1", str(frames / "%02d.png")],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return [], None
    colors: list[str] = []
    token = None
    for frame_path in sorted(frames.glob("*.png")):
        image = Image.open(frame_path).convert("RGB")
        name = _BG_NAMES.get(_nearest_bg(image.getpixel((4, 4))))
        if name and name not in colors:
            colors.append(name)
        if token is None:
            try:
                token = _read_token(image)
            except Exception:  # noqa: BLE001 读不出字就只报颜色
                token = None
    return colors, token


class _FakeXingsuan(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D102 - 静音访问日志
        pass

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/api/desktop/v1/auth/captcha"):
            # 形状对齐真实站点：id + imageDataUrl 都在，缺一个客户端就会当成没取到。
            return self._json(200, {"captcha": {"id": "cap-1", "imageDataUrl": CAPTCHA_IMAGE}})
        if self.path.startswith("/api/desktop/v1/me/group-models"):
            return self._json(
                200,
                {
                    "request_base_urls": {"openai": "http://127.0.0.1:9121/v1"},
                    "groups": [{"group_id": "grp_auto", "group_code": "auto-aggregate"}],
                    "buckets": [
                        {
                            "key_id": "key_1",
                            "key_name": "自动分组",
                            "group_id": "grp_auto",
                            "group_code": "auto-aggregate",
                            "models": _MODELS,
                        }
                    ],
                },
            )
        if self.path.startswith("/api/desktop/v1/me/api-key/material"):
            return self._json(200, {"api_key": _RELAY_KEY, "created": False})
        if self.path.rstrip("/").endswith("/api/desktop/v1/me"):
            # 权威余额：星算按「分」下发，123456 分 = ¥1234.56。
            return self._json(200, {"user": {"email": XS_EMAIL, "balance_cents": BALANCE_CENTS}})
        return self._json(404, {"error": {"code": "NOT_FOUND", "message": self.path}})

    # ---- 中转站：模型调用真的会打到这里 ----

    def _relay(self, body: dict) -> dict:
        """按请求内容作答：文字/JSON 回 echo，图片回底色，视频回三色与画面文字。"""
        content = ((body.get("messages") or [{}])[-1]).get("content")
        parts = content if isinstance(content, list) else [{"type": "text", "text": str(content)}]
        for part in parts:
            if part.get("type") in ("image_url", "video_url"):
                url = (part.get(part["type"]) or {}).get("url") or ""
                b64 = url.split(",", 1)[-1]
                if part["type"] == "image_url":
                    color = _read_image_color(base64.b64decode(b64))
                    answer = {"has_image": True, "color": color}
                else:
                    colors, token = _read_video(b64)
                    answer = {"colors": colors, "text": token}
                _STATE.setdefault("relay_calls", []).append({"kind": part["type"], "answer": answer})
                return answer
        text = "".join(str(p.get("text") or "") for p in parts if p.get("type") == "text")
        if "workbench" in text:
            return {"ok": True, "echo": "workbench"}
        answer = {"ok": True}
        _STATE.setdefault("relay_calls", []).append({"kind": "text", "answer": answer})
        return answer

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path.rstrip("/").endswith("/chat/completions"):
            if self.headers.get("Authorization") != f"Bearer {_RELAY_KEY}":
                # 密钥真的被用上了：错的密钥拿不到答案。
                return self._json(401, {"error": {"code": "INVALID_API_KEY", "message": "bad key"}})
            answer = self._relay(body)
            reply = {
                "id": "chatcmpl-accept",
                "object": "chat.completion",
                "model": body.get("model") or "stub",
                "choices": [
                    {"index": 0, "message": {"role": "assistant",
                                             "content": json.dumps(answer)},
                     "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
            return self._json(200, reply)
        if not self.path.startswith("/api/desktop/v1/auth/login"):
            return self._json(404, {"error": {"code": "NOT_FOUND", "message": self.path}})
        if not self.headers.get("X-Client"):
            # 真实边缘节点会拒掉空 UA/无客户端标识的请求，这里同样较真。
            return self._json(403, {"error": {"code": "FORBIDDEN", "message": "missing client"}})
        if body.get("email") != XS_EMAIL:
            _STATE["fail_count"] += 1
            return self._json(
                401,
                {"error": {"code": "INVALID_CREDENTIALS", "message": "邮箱或密码不正确",
                           "details": {"failCount": _STATE["fail_count"], "threshold": 3}}},
            )
        # 第 3 次失败后必须带验证码，且验证码要对。只用「有没有传 captcha_id」
        # 放行的话，一条永远猜错的验证码也能通过——那验证的就不是这条分支了。
        if not _STATE["captcha_used"]:
            if not body.get("captcha_id") or body.get("captcha_code") != CAPTCHA_CODE:
                _STATE["fail_count"] += 1
                code = "CAPTCHA_INVALID" if body.get("captcha_id") else "NEED_CAPTCHA"
                message = "图形验证码不正确" if code == "CAPTCHA_INVALID" else "请输入图形验证码"
                return self._json(
                    200,
                    {"error": {"code": code, "message": message,
                               "details": {"failCount": _STATE["fail_count"], "threshold": 3}}},
                )
        _STATE["captcha_used"] = True
        return self._json(200, {"access_token": "at", "refresh_token": "rt", "user": {"email": XS_EMAIL}})


def _serve_fake(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), _FakeXingsuan)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def main() -> int:
    out = Path(os.environ.get(
        "ACCEPTANCE_EVIDENCE_DIR",
        str(ROOT / "docs/plans/evidence/2026-11-30-xingsuan-account-login"),
    ))
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="xsai-xingsuan-accept-"))
    xs_port = 9121
    _serve_fake(xs_port)

    api_port = _free_port()
    env = {
        **os.environ,
        "PLATFORM_DATABASE_URL": f"sqlite:///{work / 'platform.db'}",
        "PLATFORM_DATA_DIR": str(work / "data"),
        "PLATFORM_XINGSUAN_SITE": f"http://127.0.0.1:{xs_port}",
        "PLATFORM_ADMIN_PASSWORD": PASSWORD,
    }
    env.pop("PLATFORM_CREDENTIAL_ENC_KEY", None)
    (work / "data").mkdir(parents=True, exist_ok=True)
    backend = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(api_port)],
        cwd=ROOT, env=env, stdout=(work / "backend.log").open("w"), stderr=subprocess.STDOUT,
    )
    # 生产是「API + worker」两个进程（见 docker-compose.yml）。探测任务是 worker 干的，
    # 不起它就只能看到任务永远排队——那样「自动分配」根本没被验证过。
    worker = subprocess.Popen(
        [sys.executable, "-m", "app.workers.runner"],
        cwd=ROOT, env=env, stdout=(work / "worker.log").open("w"), stderr=subprocess.STDOUT,
    )
    web_port = _free_port()
    web = subprocess.Popen(
        ["npm", "run", "dev", "--", "--host", "127.0.0.1", "--port", str(web_port)],
        cwd=ROOT / "web", env={**os.environ, "VITE_API_TARGET": f"http://127.0.0.1:{api_port}"},
        stdout=(work / "web.log").open("w"), stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{web_port}"
    report: dict = {
        "passed": True, "base": base, "steps": [],
        "console_errors": [], "page_errors": [], "api_5xx": [],
        "password_in_requests": [], "network": [],
    }

    def fail(step: str, why: str) -> None:
        report["passed"] = False
        report["steps"].append({"step": step, "ok": False, "why": why})

    def ok(step: str, **extra) -> None:
        report["steps"].append({"step": step, "ok": True, **extra})

    try:
        # 等后端就绪（用 /api/auth/status 探活：它不鉴权且必然存在）
        for _ in range(120):
            try:
                if subprocess.run(
                    ["curl", "-sf", f"http://127.0.0.1:{api_port}/api/auth/status"],
                    capture_output=True, timeout=2,
                ).returncode == 0:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)
        else:
            fail("backend_up", "后端未在 60s 内就绪")
            raise SystemExit(1)
        ok("backend_up")

        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("console", lambda m: report["console_errors"].append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
            page.on(
                "response",
                lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
                if "/api/" in r.url and r.status >= 500 else None,
            )

            def record(request):
                if request.method != "POST" or "/api/" not in request.url:
                    return
                body = request.post_data or ""
                report["network"].append({"url": request.url.split(base)[-1], "len": len(body)})
                # 账号密码只允许出现在登录请求体里；出现在别处就是泄密路径。
                if XS_PASSWORD in body and not request.url.endswith("/xingsuan/login"):
                    report["password_in_requests"].append(request.url)

            page.on("request", record)

            async def record_response(response):
                if "xingsuan" not in response.url:
                    return
                try:
                    body = await response.json()
                except Exception:
                    body = "<not json>"
                # 只留状态码和 status 字段，响应体里本来也不该有密码。
                report.setdefault("xingsuan_responses", []).append(
                    {"url": response.url, "code": response.status, "body": body}
                )

            page.on("response", lambda r: asyncio.ensure_future(record_response(r)))

            # 首次进入是「设置密码并进入」，之后是「进入工作台」
            await page.goto(f"{base}/#/login", wait_until="networkidle")
            await page.wait_for_timeout(600)
            fields = page.locator("input[type=password]")
            if await fields.count() >= 2:
                await fields.nth(0).fill(PASSWORD)
                await fields.nth(1).fill(PASSWORD)
                await page.click("button[type=submit]")
            else:
                await fields.first.fill(PASSWORD)
                await page.click("button[type=submit]")
            await page.wait_for_timeout(1500)
            await page.screenshot(path=str(out / "01-after-login.png"), full_page=True)

            # 账号登录是页顶的一级入口：不点任何按钮、不开弹窗，进页面就该看见它。
            await page.goto(f"{base}/#/models", wait_until="networkidle")
            await page.wait_for_timeout(800)
            visible = await page.locator(".xs-connect").is_visible()
            if not visible:
                fail("account_form_default", "模型接入页顶部应直接显示星算账号登录，不需要先点「添加模型」")
            else:
                ok("account_form_default")
            # 一级入口里不能出现「先填请求地址 / API Key」的字段：星算走账号登录，
            # 地址与密钥由平台自己换。出现了就是设计要求没落地。
            form_text = await page.locator(".xs-connect-form").inner_text()
            if "请求地址" in form_text or "API Key" in form_text:
                fail("no_manual_fields", f"账号登录表单里出现了手填字段：{form_text!r}")
            else:
                ok("no_manual_fields")
            await page.screenshot(path=str(out / "02-account-form-top.png"), full_page=True)

            await page.locator(".xs-connect-form input").nth(0).fill("wrong@example.test")
            await page.locator(".xs-connect-form input[type=password]").fill("bad-pass")
            submit = page.get_by_role("button", name="一键启用", exact=True)
            await submit.scroll_into_view_if_needed()
            await submit.click()
            await page.wait_for_timeout(2000)
            await page.screenshot(path=str(out / "03a-after-first-submit.png"), full_page=True)
            report["network_after_submit"] = list(report["network"])
            if await page.locator(".xs-connect-msg").count() == 0:
                fail("invalid_credentials_message", "点下登录按钮后没有出现任何提示文案")
                msg = ""
            else:
                msg = await page.locator(".xs-connect-msg").inner_text()
            if msg and "邮箱或密码不正确" not in msg:
                fail("invalid_credentials_message", f"未见错误提示，实际：{msg!r}")
            elif msg:
                ok("invalid_credentials_message", message=msg)
            await page.screenshot(path=str(out / "03-invalid-credentials.png"), full_page=True)

            await page.locator(".xs-connect-form input").nth(0).fill(XS_EMAIL)
            await page.locator(".xs-connect-form input[type=password]").fill(XS_PASSWORD)
            await page.get_by_role("button", name="一键启用", exact=True).click()
            await page.wait_for_timeout(2000)
            captcha_visible = await page.locator(".xs-captcha-row").is_visible()
            if not captcha_visible:
                fail("captcha_inline", "验证码没有就地出现在页顶登录表单里")
            else:
                ok("captcha_inline")
            await page.screenshot(path=str(out / "04-captcha-inline.png"), full_page=True)

            if captcha_visible:
                await page.locator(".xs-captcha-row input").fill("ab12")
            await page.get_by_role("button", name="一键启用", exact=True).click()
            await page.wait_for_timeout(3000)
            report["after_success_dom"] = await page.evaluate(
                """() => {
                  // 只数**看得见**的遮罩：Element Plus 关掉的弹窗会把 .el-overlay
                  // 留在 DOM 里（display:none），按数量数会把「已经关掉的弹窗」
                  // 当成「挡住页面的弹窗」，断言就变成了假的。
                  const visible = (el) => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && getComputedStyle(el).display !== 'none';
                  };
                  return {
                    overlays: [...document.querySelectorAll('.el-overlay')].filter(visible).length,
                    dialogTitles: [...document.querySelectorAll('.el-dialog__title')]
                      .filter(visible).map((n) => n.textContent),
                    toasts: [...document.querySelectorAll('.el-message')].map((n) => n.textContent),
                    accountInput: document.querySelector('.xs-connect input')?.value ?? null,
                  };
                }"""
            )
            await page.screenshot(path=str(out / "05a-after-captcha-submit.png"), full_page=True)
            if await page.locator(".xs-connect-msg").count():
                report["final_message"] = await page.locator(".xs-connect-msg").inner_text()
            ok("login_success", final_message=report.get("final_message", ""))
            # 成功之后不能有任何遮罩挡着：一级入口是页面内容，不该用弹窗收尾。
            if report["after_success_dom"]["overlays"]:
                fail("no_overlay_after_success", f"登录成功后仍有遮罩：{report['after_success_dom']}")

            # 注册入口：没有星算账号的人第一步是注册，且必须直达星算注册页。
            register = await page.evaluate(
                """() => {
                  const a = [...document.querySelectorAll('.xs-connect a')]
                    .find((x) => (x.textContent || '').includes('立即注册'));
                  return a ? { href: a.href, target: a.target } : null;
                }"""
            )
            if not register or "register" not in register["href"] or register["target"] != "_blank":
                fail("register_button", f"面板上没有直达注册页的「立即注册」：{register}")
            else:
                ok("register_button", href=register["href"])

            # 账号条：接入之后第一眼要能看到「多少钱、去哪充」。
            account_bar = await page.evaluate(
                """() => {
                  const bar = document.querySelector('.xs-account');
                  const link = [...(bar?.querySelectorAll('a') || [])]
                    .find((x) => (x.textContent || '').includes('充值'));
                  return {
                    present: !!bar,
                    text: (bar?.innerText || '').replace(/\\s+/g, ' ').trim(),
                    balance: bar?.querySelector('.xs-account-money .value')?.textContent?.trim() || '',
                    rechargeHref: link?.href || '',
                    formOpen: !!document.querySelector('.xs-connect-form'),
                  };
                }"""
            )
            if not account_bar["present"]:
                fail("balance_bar", "接入后没有出现账号/余额条")
            elif not account_bar["balance"].startswith("¥") or account_bar["balance"] == "¥—":
                fail("balance_bar", f"余额不是可读数字：{account_bar['balance']!r}（{account_bar['text']}）")
            else:
                ok("balance_bar", text=account_bar["text"])
            if not account_bar["rechargeHref"].endswith("/wallet.html"):
                fail("recharge_button", f"充值按钮没有指向星算钱包页：{account_bar['rechargeHref']!r}")
            else:
                ok("recharge_button", href=account_bar["rechargeHref"])
            if account_bar["formOpen"]:
                fail("form_collapsed_after_login", "接入成功后登录表单仍然占着版面")
            else:
                ok("form_collapsed_after_login")

            await page.goto(f"{base}/#/models", wait_until="networkidle")
            await page.wait_for_timeout(1500)
            rows = await page.locator(".ui-table tbody tr.clickable").count()
            if rows < 3:
                fail("models_imported", f"期望至少 3 个模型行，实际 {rows}")
            else:
                ok("models_imported", rows=rows)
            await page.screenshot(path=str(out / "05-models-imported.png"), full_page=True)

            await page.click(".ui-tab:has-text('工作分配')", timeout=10000)
            await page.wait_for_timeout(1500)

            # 探测是 worker 异步做的，分配要等探测出结论。这里主动等结果，
            # 而不是截一张「还在 testing」的快照就宣布通过。
            # 用真账号密码直接走一次登录接口拿 token：不依赖前端把 token 放在哪。
            token = json.loads(subprocess.run(
                ["curl", "-sf", "-X", "POST", "-H", "Content-Type: application/json",
                 "-d", json.dumps({"password": PASSWORD}),
                 f"http://127.0.0.1:{api_port}/api/auth/login"],
                capture_output=True, text=True, timeout=10,
            ).stdout or "{}").get("token", "")
            deadline = time.time() + 180
            slots: dict = {}
            while time.time() < deadline:
                body = json.loads(subprocess.run(
                    ["curl", "-sf", "-H", f"Authorization: Bearer {token}",
                     f"http://127.0.0.1:{api_port}/api/model-access/assignments"],
                    capture_output=True, text=True, timeout=10,
                ).stdout or "{}")
                slots = {a.get("work_type"): a.get("primary_model_id")
                         for a in body.get("assignments", [])}
                if all(slots.get(w) for w in ("text_analysis", "cover_classify", "video_understanding")):
                    break
                await asyncio.sleep(2)
            report["assignments"] = slots
            missing = [w for w in ("text_analysis", "cover_classify", "video_understanding")
                       if not slots.get(w)]
            if missing:
                fail("auto_assignment", f"探测结束后仍未自动填上的槽位：{missing}；实际 {slots}")
            else:
                ok("auto_assignment", slots=slots)
            await page.reload(wait_until="networkidle")
            await page.wait_for_timeout(1200)
            await page.click(".ui-tab:has-text('工作分配')", timeout=10000)
            await page.wait_for_timeout(1200)
            await page.screenshot(path=str(out / "06-assignments.png"), full_page=True)

            # ---- 余额显示（供应商卡片在「供应商管理」弹窗里）----
            # 入口按钮只在「已导入模型」tab 上，所以先切回来。
            await page.click(".ui-tab:has-text('已导入模型')", timeout=10000)
            await page.wait_for_timeout(600)
            await page.get_by_role("button", name="供应商管理").click(timeout=10000)
            await page.wait_for_timeout(1200)
            balance_text = ""
            metric = page.locator(".provider-row .metric").first
            if await metric.count():
                balance_text = (await metric.inner_text()).replace("\n", " ").strip()
            report["balance_text"] = balance_text
            expected = f"¥{BALANCE_CENTS / 100:.2f}"
            if expected not in balance_text:
                fail("balance_shown", f"供应商卡片没显示登录时读到的权威余额，期望 {expected}，实际 {balance_text!r}")
            else:
                ok("balance_shown", text=balance_text)

            # 刷新失败时必须保留上次数字并标「上次」，不能抹成空、也不能只留一个红字。
            _STATE["billing_down"] = True

            async def billing_down(route):
                await route.fulfill(status=502, body="bad gateway")

            await page.route("**/dashboard/billing/**", billing_down)
            await metric.click()
            await page.wait_for_timeout(1500)
            stale_text = (await metric.inner_text()).replace("\n", " ").strip()
            report["balance_after_failed_refresh"] = stale_text
            if expected not in stale_text or "上次" not in stale_text:
                fail(
                    "balance_kept_on_failed_refresh",
                    f"刷新失败后应保留 {expected} 并标注「上次」，实际 {stale_text!r}",
                )
            else:
                ok("balance_kept_on_failed_refresh", text=stale_text)
            await page.screenshot(path=str(out / "07-balance.png"), full_page=True)
            await page.unroute("**/dashboard/billing/**")

            # 探测结论必须来自真实调用：中转站真的被打了，且真的按内容作答。
            report["relay_calls"] = _STATE.get("relay_calls", [])
            kinds = {c["kind"] for c in report["relay_calls"]}
            if {"image_url", "video_url"} - kinds:
                fail("probe_hit_relay", f"能力探测没有真的打到中转站，实际只出现：{sorted(kinds)}")
            else:
                ok("probe_hit_relay", calls=len(report["relay_calls"]))

            await browser.close()
    finally:
        for proc in (web, backend, worker):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    if report["console_errors"]:
        fail("no_console_errors", str(report["console_errors"][:5]))
    if report["page_errors"]:
        fail("no_page_errors", str(report["page_errors"][:5]))
    if report["api_5xx"]:
        fail("no_api_5xx", str(report["api_5xx"][:5]))
    if report["password_in_requests"]:
        fail("password_not_echoed", "登录请求之外还出现了账号密码")

    report["work_dir"] = str(work)
    (out / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("passed", "steps", "console_errors", "page_errors", "api_5xx", "password_in_requests")}, ensure_ascii=False, indent=2))
    print("evidence:", out)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

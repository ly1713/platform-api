"""模型能力：能力表照抄 + 手动实测覆盖。

**默认不再自动探测。** 能力首先来自开源目录（``app.services.model_catalog``，
models.dev）：型号是不是对话模型、能不能看图/看视频、支不支持 JSON 输出，目录里
本来就有，逐条打上游既贵又慢，还会因为探测请求本身不合规（例如给不接受自定义
temperature 的模型强塞 ``temperature=0``）把可用模型误判成不可用。

自动探测保留成**手动触发**的动作：用户在页面上点「重新检测」时才真的打一次上游，
结果来源记为 ``probe``，优先级高于能力表。手工标记（``manual_override``）最高。
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import shutil
import tempfile
from datetime import datetime
from io import BytesIO
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_credential, redact_text
from app.models import AiModel, AiProvider, ModelAssignment
from app.modules import model_protocols
from app.services import model_catalog

logger = logging.getLogger("platform.model_probe")

# v3：请求构造与错误归因都换了，v2 的结论不再可信。
#
# v2 的探针有两个硬伤，在 NAS 上实测过：视频用 `{"type": "video_url"}` 发送，
# 而这个内容类型在 OpenAI chat 协议里根本不存在，网关会静默丢弃——模型收到
# 的是「没有视频」，于是 44 个模型的视频项全被判 false；同时无条件塞
# `temperature: 0`，让不接受自定义 temperature 的型号直接回 400，被记成
# 「模型不能用」。这两条都是探针自己的错，却写成了模型的结论。
#
# v2 只证明「模型返回了红蓝」；v1 连画面文字都不要求。存量的 v1/v2 结论因此
# 一律不再可信，见 `capabilities_of` 的版本判定。
_PROBE_VERSION = "v3"

# 探针视频的三种颜色，顺序即时间顺序。
_VIDEO_SEQUENCE = (
    ("red", (220, 30, 30)),
    ("blue", (30, 60, 220)),
    ("green", (30, 170, 80)),
)

_IMAGE_COLORS = {
    "red": (220, 30, 30),
    "blue": (30, 60, 220),
    "green": (30, 170, 80),
}

# Vision probes ask for a color; Chinese-capable models often answer 红色/蓝色/绿色
# even when instructed to use English. Accept both spellings instead of treating a
# correct visual answer as "model did not read the image".
_COLOR_ALIASES = {
    "red": "red", "红色": "red", "红": "red",
    "blue": "blue", "蓝色": "blue", "蓝": "blue",
    "green": "green", "绿色": "green", "绿": "green",
}


def _normalize_color(value: object) -> str:
    """Map an English or Chinese color answer onto red/blue/green."""
    text = str(value or "").strip().lower()
    return _COLOR_ALIASES.get(text, _COLOR_ALIASES.get(text.rstrip("色"), ""))


def _decrypt_key(provider: AiProvider) -> str:
    if not provider.api_key_encrypted:
        return ""
    return str(decrypt_credential(provider.api_key_encrypted).get("api_key") or "")


def _choose_probe_color() -> str:
    return random.choice(list(_IMAGE_COLORS))


def _red_image(color: str | None = None) -> bytes:
    """生成探测图片；默认红色，颜色可由探针运行时随机指定。"""

    from PIL import Image

    rgb = _IMAGE_COLORS.get(color or "red", _IMAGE_COLORS["red"])
    image = Image.new("RGB", (16, 16), rgb)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _probe_token() -> str:
    """随机 4 位大写字母数字：防止模型靠常识或历史会话猜出画面文字。"""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(random.choice(alphabet) for _ in range(4))


def _frame_png(rgb: tuple[int, int, int], token: str) -> bytes:
    """单帧：纯色底 + 大号白字 token。字号够大才能在压缩后仍可辨认。"""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (640, 360), rgb)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=96)
    except TypeError:  # 老版本 Pillow 没有 size 参数
        font = ImageFont.load_default()
    # 居中：不依赖字体度量，左右各留等宽，视觉上足够正中。
    draw.text((212, 128), token, font=font, fill=(255, 255, 255))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


async def _sequence_video(work_dir: str | Path, token: str, *, seconds: int = 3) -> bytes:
    """生成「红 → 蓝 → 绿」三段、每段都写着同一个 token 的测试视频。

    为什么是序列而不是单帧：单帧图像 + 纯色块无法区分「真的按时间读视频」和
    「只看了一张缩略图」；拆解要的正是时间顺序上的画面变化，探针必须能证伪。
    ffmpeg 经 ``proc.run_tool`` 异步执行（带超时/取消），不冻结 worker。
    """
    from app.core import proc

    out = Path(work_dir) / "probe.mp4"
    frames_dir = Path(work_dir) / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    concat_lines: list[str] = []
    for index, (_name, rgb) in enumerate(_VIDEO_SEQUENCE):
        frame = frames_dir / f"{index}.png"
        frame.write_bytes(_frame_png(rgb, token))
        concat_lines.append(f"file '{frame}'")
        concat_lines.append("duration 1")
    # concat demuxer 需要最后一条重复，否则末段时长会被吞掉。
    last_frame = frames_dir / f"{len(_VIDEO_SEQUENCE) - 1}.png"
    concat_lines.append(f"file '{last_frame}'")
    playlist = frames_dir / "list.txt"
    playlist.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    res = await proc.run_tool(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(playlist),
            "-vf",
            "fps=10,format=yuv420p",
            "-c:v",
            "libx264",
            "-t",
            str(seconds),
            "-movflags",
            "+faststart",
            str(out),
        ],
        timeout=120,
    )
    if res.timed_out or res.returncode != 0 or not out.exists():
        tail = " | ".join((res.stderr or "").strip().splitlines()[-3:])
        raise RuntimeError(f"ffmpeg 生成视频探针失败: {tail}")
    return out.read_bytes()


def _parse_json_text(text: str) -> dict:
    """解析探测响应里的 JSON 对象；不是对象就抛协议异常，不让调用方崩在 .get 上。"""
    raw = (text or "").strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end <= start:
            raise model_protocols.SchemaMismatchError("探测响应不是合法 JSON") from None
        try:
            parsed = json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            raise model_protocols.SchemaMismatchError("探测响应不是合法 JSON") from None
    if not isinstance(parsed, dict):
        raise model_protocols.SchemaMismatchError("探测响应不是 JSON 对象")
    return parsed


def _failure_detail(exc: BaseException, api_key: str, *, limit: int = 512) -> str:
    """把异常变成**一定能读懂**的失败原因。

    ``str(httpx.ReadTimeout(''))`` 在 httpx 里就是空字符串——超时这种最常见、
    最需要提示的失败，写进库里的 ``detail`` 过去是一个空串，页面上什么都没显示。
    这里兜底成「类型 + 秒数」这类可执行的信息。
    """
    raw = redact_text(str(exc or ""), extra_secrets=(api_key,)).strip()
    if raw:
        return raw[:limit]
    name = type(exc).__name__
    if isinstance(exc, httpx.TimeoutException):
        return f"上游超时（{name}）：模型在等待时间内没有返回，可放宽超时或稍后重试"[:limit]
    if isinstance(exc, httpx.TransportError):
        return f"网络失败（{name}）：连不上上游，检查出口代理与供应商地址"[:limit]
    return f"探测失败（{name}），上游没有给出更多信息"[:limit]


async def _temperature_supported(model_key: str) -> bool | None:
    """能力表说这个型号支不支持自定义 temperature；没收录返回 None（照原样发）。"""
    entry = await model_catalog.lookup(model_key)
    return None if entry is None else entry.temperature


async def _chat(
    provider,
    model: str,
    *,
    request: dict,
    api_key: str,
    timeout: float,
    protocol: str | None = None,
    supports_temperature: bool | None = None,
) -> dict:
    effective = protocol or model_protocols.resolve_protocol(None, provider)
    if supports_temperature is None:
        supports_temperature = await _temperature_supported(model)
    built = model_protocols.chat_request(
        provider,
        model,
        request,
        api_key=api_key,
        protocol=effective,
        supports_temperature=supports_temperature,
    )
    data = await model_protocols.send_request(built, timeout=timeout)
    return model_protocols.parse_chat_response(effective, data)


async def _video_chat(
    provider,
    model: str,
    video_b64: str,
    prompt: str,
    *,
    transport: str,
    api_key: str,
    timeout: float,
    protocol: str | None = None,
) -> dict:
    supports_temperature = await _temperature_supported(model)
    built = model_protocols.video_request(
        provider,
        model,
        video_b64,
        prompt,
        transport=transport,
        api_key=api_key,
        protocol=protocol,
        temperature=0.2,
        supports_temperature=supports_temperature,
    )
    data = await model_protocols.send_request(built, timeout=timeout)
    # video transport 与对话协议可能不同；响应按 transport 对应协议解析。
    response_protocol = "gemini" if transport == "gemini_inline" else "openai"
    return model_protocols.parse_chat_response(response_protocol, data)


def _capability(
    *,
    value: bool,
    source: str,
    revision: int,
    protocol: str,
    detail: str,
    extra: dict | None = None,
) -> dict:
    out = {
        "value": bool(value),
        "source": source,
        "config_revision": revision,
        # 生效协议也写进能力记录：协议变了旧结论即失效（capabilities_of 比对）。
        "protocol": protocol,
        "probe_version": _PROBE_VERSION,
        "checked_at": datetime.utcnow().isoformat() + "Z",
        "detail": detail,
    }
    if extra:
        out.update(extra)
    return out


def _catalog_capability(
    *, value: bool | None, entry, revision: int, protocol: str, name: str
) -> dict:
    """把能力表结论包成与探测记录同构的一条。``None`` 表示没有依据。"""
    from app.services.model_catalog import describe

    return {
        "value": None if value is None else bool(value),
        "source": "catalog",
        "config_revision": revision,
        "protocol": protocol,
        "probe_version": _PROBE_VERSION,
        "checked_at": datetime.utcnow().isoformat() + "Z",
        "detail": describe(entry),
        "catalog_model": getattr(entry, "matched", ""),
        "catalog_kind": getattr(entry, "kind", ""),
        "catalog_temperature": getattr(entry, "temperature", None),
        "capability": name,
    }


async def apply_catalog_capabilities(
    db: Session, model_id: int, *, entry=None
) -> AiModel:
    """按能力表写一版结论；不覆盖任何 ``probe`` / ``manual_override`` 记录。

    导入后调用它，页面立刻就有能力结论，用户不必等后台探测跑完 44 个模型。
    """
    model = db.get(AiModel, model_id)
    if model is None:
        raise ValueError(f"模型不存在: {model_id}")
    if entry is None:
        entry = await model_catalog.lookup(model.model_key)
    return _write_catalog_capabilities(db, model, entry)


async def apply_catalog_capabilities_for_provider(db: Session, provider_id: int) -> list[AiModel]:
    """一次导入多个模型时批量写，只拉一次目录。"""
    rows = db.scalars(select(AiModel).where(AiModel.provider_id == provider_id)).all()
    index = await model_catalog.load_catalog()
    out = []
    for row in rows:
        entry = await model_catalog.lookup(row.model_key, index=index)
        out.append(await apply_catalog_capabilities(db, row.id, entry=entry))
    return out


def apply_catalog_capabilities_sync(db: Session, model_id: int, *, entry=None) -> AiModel:
    """同步版：只查内置表，不联网、不 await。

    同步 API 端点（如 ``POST /models/import``）里不能用 ``await``，而拉远端目录是
    异步的。这里只认内置表——它覆盖本实例在用的型号；没收录就写「未收录」，等
    用户在页面上点重新检测或后台任务再补，绝不在请求线程里阻塞 30 秒去拉 6.7MB。
    """
    model = db.get(AiModel, model_id)
    if model is None:
        raise ValueError(f"模型不存在: {model_id}")
    if entry is None:
        row = model_catalog.BUILTIN_ROWS.get(model.model_key)
        entry = (
            model_catalog._from_row(row, matched=f"builtin:{model.model_key}")
            if row is not None
            else None
        )
    return _write_catalog_capabilities(db, model, entry)


def _write_catalog_capabilities(db: Session, model: AiModel, entry) -> AiModel:
    """真正写库的部分；同步/异步两条路径共用，避免两份判定逻辑走偏。"""
    provider = db.get(AiProvider, model.provider_id)
    if provider is None:
        raise ValueError(f"模型所属供应商不存在: {model.provider_id}")

    if entry is None:
        model.probe_status = "untested"
        model.probe_error = ""
        db.commit()
        db.refresh(model)
        return model

    revision = int(provider.config_revision or 1)
    protocol = model_protocols.resolve_protocol(model, provider)
    caps = dict(model.capabilities or {})
    for name in model_catalog.CAPABILITY_KEYS:
        current = caps.get(name) if isinstance(caps.get(name), dict) else {}
        # 实测与手工结论是用户/上游的事实，能力表不许覆盖。
        if current.get("source") in ("probe", "manual_override"):
            continue
        caps[name] = _catalog_capability(
            value=entry.as_capabilities().get(name),
            entry=entry,
            revision=revision,
            protocol=protocol,
            name=name,
        )
    model.capabilities = caps

    if entry.kind not in ("chat", "unknown"):
        # 向量/生成类模型根本不吃对话请求：标成「不适用」而不是「检测失败」，
        # 用户一眼就能看懂，也不会再被派活。
        model.probe_status = "not_applicable"
        model.probe_error = ""
    elif entry.kind == "unknown":
        # 目录没说清是什么型号（如聚合站的 omni）。这不是「检测失败」——那是把
        # 能力表的空白说成故障。标成未收录，等人工实测或标记。
        model.probe_status = "untested"
        model.probe_error = ""
    elif caps.get("text") and caps["text"].get("value") is False:
        model.probe_status = "failed"
        model.probe_error = caps["text"].get("detail", "")
    else:
        model.probe_status = "catalogued"
        model.probe_error = ""
    model.probe_started_at = None
    model.probed_at = datetime.utcnow()
    db.commit()
    db.refresh(model)
    return model


async def _probe_json_mode_with(
    provider,
    model: AiModel,
    api_key: str,
    prompt: str,
    timeout: float,
    *,
    protocol: str,
) -> tuple[dict, str]:
    """按指定协议完成一次 JSON 能力探测；必要时退回 prompt-only JSON 模式。"""
    response_format = {"type": "json_object"}
    try:
        result = await _chat(
            provider,
            model.model_key,
            request={
                "messages": [
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0,
                "response_format": response_format,
            },
            api_key=api_key,
            timeout=timeout,
            protocol=protocol,
        )
        parsed = _parse_json_text(result["text"])
        if not isinstance(parsed, dict):
            raise model_protocols.SchemaMismatchError("探测返回不是 JSON 对象")
        return parsed, "json_mode"
    except model_protocols.ModelProtocolError:
        raise
    except Exception as first:
        if model_protocols.classify_error(first) != "bad_request":
            raise
        result = await _chat(
            provider,
            model.model_key,
            request={
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
            },
            api_key=api_key,
            timeout=timeout,
            protocol=protocol,
        )
        parsed = _parse_json_text(result["text"])
        if not isinstance(parsed, dict):
            raise model_protocols.SchemaMismatchError("探测返回不是 JSON 对象")
        return parsed, "prompt_only"


_PROBE_CANDIDATE_ORDER = ("openai", "anthropic", "gemini")


def _protocol_candidates(current: str) -> list[str]:
    """候选协议顺序：先试当前生效协议，再试其余两族（去重，保持稳定顺序）。"""
    ordered = [current] + [p for p in _PROBE_CANDIDATE_ORDER if p != current]
    seen: list[str] = []
    for name in ordered:
        if name and name not in seen:
            seen.append(name)
    return seen


async def _detect_protocol(
    provider, model: AiModel, api_key: str, *, text: bool, timeout: float
) -> tuple[str, str, dict | None, str]:
    """判定并可能固化模型协议。

    返回 ``(生效协议, 说明, 文本探测结果, 探测模式)``；文本探测结果用于复用，
    避免判定协议与记录「文字/JSON」能力各打一次上游：
    - ``manual``：用户已指定，直接用，不试其他；
    - 自动：按候选顺序实测，第一个能从文本探测拿到合格 JSON 的胜出并固化为 ``auto``；
      若胜出者恰好是继承协议，则保持 ``inherit``（跟随供应商，不 pin）；
    - 全部失败：保持继承协议（能力在后续子探测里照常记为失败）。
    """
    inherited = model_protocols.resolve_protocol(None, provider)
    source = str(getattr(model, "protocol_source", "") or "inherit")

    if source == "manual" and getattr(model, "protocol", None):
        manual = model_protocols.validate_protocol(model.protocol)
        return manual, "用户指定协议", None, ""

    if not text:
        # 未做文本探测（例如只测视频）时无法判定，沿用继承协议。
        return inherited, "未做文本探测，沿用供应商协议", None, ""

    prompt = '只输出 JSON：{"ok": true, "echo": "workbench"}'
    last_error = ""
    for candidate in _protocol_candidates(inherited):
        try:
            parsed, mode = await _probe_json_mode_with(
                provider, model, api_key, prompt, timeout, protocol=candidate
            )
        except Exception as exc:  # noqa: BLE001 试错协议：一个失败就换下一个
            last_error = _failure_detail(exc, api_key, limit=200)
            continue
        if parsed.get("ok") is True and parsed.get("echo") == "workbench":
            if candidate == inherited:
                # 继承协议即可用：不 pin，跟随供应商后续变化。
                model.protocol = None
                model.protocol_source = "inherit"
                return candidate, "沿用供应商协议", parsed, mode
            model.protocol = candidate
            model.protocol_source = "auto"
            return candidate, f"自动判定为 {candidate}", parsed, mode

    if last_error:
        logger.info("协议自动判定未成功，沿用供应商协议 %s：%s", inherited, last_error)
    return inherited, "未能自动判定，沿用供应商协议", None, ""


async def probe_model(
    db: Session,
    model_id: int,
    *,
    text: bool = True,
    image: bool = True,
    video: bool = True,
) -> AiModel:
    """探测模型能力并写回 ``ai_model``；单项失败不影响其他项。

    协议默认自动判定：手动的（``protocol_source=manual``）直接用；否则按候选顺序
    实测挑第一个能返回合格 JSON 的协议并固化（``auto``）。探测得出的协议一致用于
    图片/视频子探测，避免「文本通了、看图却按另一个协议发」。
    """
    model = db.get(AiModel, model_id)
    if model is None:
        raise ValueError(f"模型不存在: {model_id}")
    provider = db.get(AiProvider, model.provider_id)
    if provider is None:
        model.probe_status = "failed"
        model.probe_error = "供应商不存在，无法探测"
        model.probe_started_at = None
        db.commit()
        raise ValueError(f"模型所属供应商不存在: {model.provider_id}")
    api_key = _decrypt_key(provider)
    if not api_key:
        model.probe_status = "failed"
        model.probe_error = "供应商没有可用访问密钥，无法探测"
        model.probe_started_at = None
        db.commit()
        raise ValueError("供应商没有可用访问密钥，无法探测")

    revision = int(provider.config_revision or 1)
    caps = dict(model.capabilities or {})
    statuses: list[str] = []
    # 先定协议：文本探测既产出能力，也用来判定协议。
    effective_protocol, protocol_detail, text_probe, text_mode = await _detect_protocol(
        provider, model, api_key, text=text, timeout=30
    )
    cap_extra = {"protocol_detail": protocol_detail}

    if text:
        if text_probe is not None:
            # 协议判定阶段已经打过一次文本探测，直接复用，不重复计费。
            ok = True
            detail = f"通过文本与 JSON 输出探测（{protocol_detail}）"
            caps["text"] = _capability(
                value=True, source="probe", revision=revision,
                protocol=effective_protocol, detail=detail, extra=cap_extra,
            )
            caps["json"] = _capability(
                value=True, source="probe", revision=revision,
                protocol=effective_protocol,
                detail=f"JSON 输出可用（{text_mode}）",
                extra={"mode": text_mode, **cap_extra},
            )
            statuses.append("ok")
        else:
            prompt = '只输出 JSON：{"ok": true, "echo": "workbench"}'
            try:
                parsed, mode = await _probe_json_mode_with(
                    provider, model, api_key, prompt, 30, protocol=effective_protocol
                )
                ok = parsed.get("ok") is True and parsed.get("echo") == "workbench"
                detail = "通过文本与 JSON 输出探测" if ok else "JSON 内容不符合要求"
                caps["text"] = _capability(
                    value=ok, source="probe", revision=revision,
                    protocol=effective_protocol, detail=detail, extra=cap_extra,
                )
                caps["json"] = _capability(
                    value=ok, source="probe", revision=revision,
                    protocol=effective_protocol,
                    detail=f"JSON 输出{'可用' if ok else '不符合要求'}（{mode}）",
                    extra={"mode": mode, **cap_extra},
                )
                statuses.append("ok" if ok else "failed")
            except Exception as exc:  # noqa: BLE001 单项失败不能中断其他探测
                detail = _failure_detail(exc, api_key)
                caps["text"] = _capability(
                    value=False, source="probe", revision=revision,
                    protocol=effective_protocol, detail=detail,
                )
                caps["json"] = _capability(
                    value=False, source="probe", revision=revision,
                    protocol=effective_protocol, detail=detail,
                )
                statuses.append("failed")

    if image:
        color = _choose_probe_color()
        try:
            image_bytes = _red_image(color)
            import base64

            data_uri = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
            result = await _chat(
                provider,
                model.model_key,
                request={
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": '看图后只输出 JSON：{"has_image": true|false, "color": "颜色"}。只依据图片内容。',
                                },
                                {"type": "image_url", "image_url": {"url": data_uri}},
                            ],
                        }
                    ],
                    "temperature": 0,
                },
                api_key=api_key,
                timeout=45,
                protocol=effective_protocol,
            )
            parsed = _parse_json_text(result["text"])
            answer = _normalize_color((parsed or {}).get("color"))
            ok = bool((parsed or {}).get("has_image")) and answer == color
            detail = "通过图片颜色探测" if ok else "模型未正确识别图片"
            caps["image"] = _capability(
                value=ok, source="probe", revision=revision,
                protocol=effective_protocol, detail=detail, extra=cap_extra,
            )
            statuses.append("ok" if ok else "failed")
        except Exception as exc:  # noqa: BLE001
            caps["image"] = _capability(
                value=False,
                source="probe",
                revision=revision,
                protocol=effective_protocol,
                detail=_failure_detail(exc, api_key),
            )
            statuses.append("failed")

    if video:
        # 两个 Openai 兼容网关对「mp4 放哪个 content 字段」的要求相反：
        # NAS 网关吃 image_url（video_url 被静默丢弃），启元网关吃 video_url
        # （image_url 里的 mp4 会被当图片解码并回 400）。两个都试，谁通过记谁。
        default_transport = model_protocols.normalize_transport(effective_protocol, None)
        candidates = [default_transport]
        if effective_protocol == "openai":
            for candidate in ("openai_video_url", "openai_video_type"):
                if candidate not in candidates:
                    candidates.append(candidate)

        def _video_extra(transport: str) -> dict:
            return {
                "transport": transport,
                "auth_style": model_protocols.auth_style_for_transport(transport),
                **cap_extra,
            }

        if shutil.which("ffmpeg") is None:
            caps["video"] = _capability(
                value=False,
                source="probe",
                revision=revision,
                protocol=effective_protocol,
                detail="未安装 ffmpeg，无法生成视频探针",
                extra=_video_extra(default_transport),
            )
            statuses.append("skipped")
        else:
            try:
                import base64

                token = _probe_token()
                with tempfile.TemporaryDirectory(prefix="model-probe-") as work_dir:
                    video_bytes = await _sequence_video(work_dir, token)
                video_b64 = base64.b64encode(video_bytes).decode("ascii")
                expected = [name for name, _rgb in _VIDEO_SEQUENCE]
                attempts: list[dict] = []
                chosen: dict | None = None
                for candidate in candidates:
                    try:
                        result = await _video_chat(
                            provider,
                            model.model_key,
                            video_b64,
                            "这是一段按时间顺序播放的视频。只依据画面内容输出 JSON："
                            '{"colors": ["三个颜色按出现顺序"], "text": "画面里出现的文字"}。'
                            "不要猜，看不清就填 null。",
                            transport=candidate,
                            api_key=api_key,
                            timeout=300,
                            protocol=effective_protocol,
                        )
                        parsed = _parse_json_text(result["text"])
                        raw_colors = parsed.get("colors")
                        colors = (
                            [_normalize_color(c) for c in raw_colors]
                            if isinstance(raw_colors, list)
                            else []
                        )
                        # 只认前缀匹配：多报比少报好，但顺序必须对。
                        order_ok = colors[: len(expected)] == expected
                        text_ok = (
                            str(parsed.get("text") or "").strip().upper().find(token) >= 0
                        )
                        ok = order_ok and text_ok
                        if ok:
                            detail = "通过视频序列探测（三色顺序 + 画面文字均正确）"
                        elif not order_ok:
                            detail = (
                                "模型未按时间顺序读到画面：期望 "
                                + "/".join(expected)
                                + f"，实际 {colors or '空'}"
                            )
                        else:
                            detail = "模型读到了颜色但没读到画面文字：该模型可能只做低分辨率抽帧或转述字幕"
                        attempts.append(
                            {
                                "transport": candidate,
                                "ok": ok,
                                "sequence_ok": order_ok,
                                "text_ok": text_ok,
                                "detail": detail,
                                "structured": isinstance(parsed, dict),
                            }
                        )
                        if ok:
                            chosen = attempts[-1]
                            break
                        # 模型有结构化回应（只是没通过）：留下作为失败说明，
                        # 且优先于「上游报错」那种没拿到回应的失败。
                        if chosen is None or not chosen.get("structured"):
                            chosen = attempts[-1]
                    except Exception as exc:  # noqa: BLE001
                        detail = _failure_detail(exc, api_key)
                        attempts.append(
                            {
                                "transport": candidate,
                                "ok": False,
                                "sequence_ok": False,
                                "text_ok": False,
                                "detail": detail,
                                "structured": False,
                            }
                        )
                        if chosen is None:
                            chosen = attempts[-1]
                if chosen is None:
                    chosen = {
                        "transport": default_transport,
                        "ok": False,
                        "sequence_ok": False,
                        "text_ok": False,
                        "detail": "视频探测未产生结果",
                    }
                caps["video"] = _capability(
                    value=bool(chosen["ok"]),
                    source="probe",
                    revision=revision,
                    protocol=effective_protocol,
                    detail=chosen["detail"],
                    extra={
                        **_video_extra(chosen["transport"]),
                        # 拆解用的正是「时间顺序 + 画面文字」，把这两项单独记账，
                        # 失败时页面能直接告诉用户是哪一项不达标。
                        "sequence_ok": bool(chosen.get("sequence_ok")),
                        "text_ok": bool(chosen.get("text_ok")),
                        # 每个形态各试了一次，隐私/长度可控，只留必要的说明。
                        "attempts": [
                            {
                                "transport": item["transport"],
                                "ok": bool(item["ok"]),
                                "detail": item["detail"],
                            }
                            for item in attempts
                        ],
                    },
                )
                statuses.append("ok" if chosen["ok"] else "failed")
            except Exception as exc:  # noqa: BLE001
                caps["video"] = _capability(
                    value=False,
                    source="probe",
                    revision=revision,
                    protocol=effective_protocol,
                    detail=_failure_detail(exc, api_key),
                    extra=_video_extra(default_transport),
                )
                statuses.append("failed")

    model.capabilities = caps
    if "ok" in statuses and ("failed" in statuses or "skipped" in statuses):
        model.probe_status = "partial"
    elif "ok" in statuses:
        model.probe_status = "passed"
    elif "skipped" in statuses and all(s == "skipped" for s in statuses):
        model.probe_status = "skipped"
    else:
        model.probe_status = "failed"
    model.probe_error = "; ".join(
        redact_text(str((caps.get(k) or {}).get("detail", "")), extra_secrets=(api_key,))
        for k in ("text", "json", "image", "video")
        if (caps.get(k) or {}).get("value") is False
    )[:2000]
    model.probe_started_at = None
    model.probed_at = datetime.utcnow()
    # Only a successful real probe of the legacy model clears the pending flag.
    # A failed/partial probe must keep the warning visible until the gap is fixed
    # or the user explicitly overrides the capability.
    if model.probe_status in ("passed", "partial"):
        for assignment in db.scalars(
            select(ModelAssignment).where(ModelAssignment.primary_model_id == model.id)
        ).all():
            assignment.legacy_pending_validation = False
    db.commit()
    db.refresh(model)
    return model


async def set_manual_video_capability(
    db: Session,
    model_id: int,
    *,
    value: bool,
    transport: str | None = None,
    reason: str = "",
) -> AiModel:
    """用户手工确认视频能力；来源固定为 manual_override。"""
    model = db.get(AiModel, model_id)
    if model is None:
        raise ValueError(f"模型不存在: {model_id}")
    provider = db.get(AiProvider, model.provider_id)
    if provider is None:
        raise ValueError(f"模型所属供应商不存在: {model.provider_id}")
    effective_protocol = model_protocols.resolve_protocol(model, provider)
    normalized = model_protocols.normalize_transport(effective_protocol, transport)
    caps = dict(model.capabilities or {})
    caps["video"] = _capability(
        value=bool(value),
        source="manual_override",
        revision=int(provider.config_revision or 1),
        protocol=effective_protocol,
        detail=reason or ("用户手工确认支持视频" if value else "用户手工确认不支持视频"),
        extra={
            "transport": normalized,
            "auth_style": model_protocols.auth_style_for_transport(normalized),
            "reason": reason,
        },
    )
    caps["manual_override"] = {"video": bool(value), "reason": reason}
    model.capabilities = caps
    for assignment in db.scalars(
        select(ModelAssignment).where(ModelAssignment.primary_model_id == model.id)
    ).all():
        assignment.legacy_pending_validation = False
    db.commit()
    db.refresh(model)
    return model

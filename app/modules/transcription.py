"""faster-whisper 转录封装。

红线：faster-whisper 不直接暴露为 API，只能经队列 + worker 调用（本模块由
workers/handlers.py 的 handle_transcribe 调用）。模型按需懒加载并进程内缓存，
避免每个任务重复加载权重。

依赖：faster-whisper（pyproject 主依赖）+ ffmpeg（PATH）。CPU 默认 int8 量化。
"""

import asyncio
import logging
import os
import threading
import time
from pathlib import Path

from app.config import settings
from app.domain.transcription import SKIP_REASON_NO_AUDIO, SKIP_REASON_NO_SPEECH

# 2026-12-23 NAS 事故：v1.0.45 升级重建 worker 容器后 HF 缓存丢失，首次下载
# faster-whisper-medium 时 huggingface_hub 的 xet 传输路径无限挂起（.incomplete
# 停在 469MB，不报错也不超时），把默认 1 槽的 heavy 车道占死 16 小时。
# 强制走普通 HTTP 下载并给下载/元数据请求设超时（setdefault：运维仍可用环境变量覆盖）。
# 必须在 faster_whisper / huggingface_hub 首次导入前生效，所以放在模块顶部。
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "30")
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "30")

logger = logging.getLogger("platform.transcription")


class NoAudioContentError(Exception):
    """素材没有可解码的音频内容（无音轨/音轨为空），属于内容事实而非转录故障。"""


#: ffmpeg 在输入没有音频流时的错误特征（不同版本措辞略有差异）。
_NO_AUDIO_STDERR_MARKERS = (
    "does not contain any stream",
    "matches no streams",
)


def _is_no_audio_ffmpeg_error(stderr: str) -> bool:
    lowered = (stderr or "").lower()
    return any(marker in lowered for marker in _NO_AUDIO_STDERR_MARKERS)


def _no_speech_result(reason: str) -> dict:
    return {
        "language": "",
        "model": "",
        "segments": [],
        "full_text": "",
        "no_speech": True,
        "no_speech_reason": reason,
    }

_model = None  # 进程内缓存的 WhisperModel
_model_key: tuple | None = None
# 模型加载必须串行。worker 有多个并发槽，两槽同时进来都会看到 `_model is None`，
# 于是各加载一份权重（medium/int8 约 1.5GB）。2026-12-08 NAS 生产事故里日志实锤：
# 17:17:52.540 与 17:17:52.545 两行「加载 whisper 模型 medium」相差 5 毫秒，
# 内存因此翻倍，叠加长音频解码冲到 6GB 被内核 OOM 杀掉，worker 反复重启 35 次。
# 用普通 Lock 而非 asyncio.Lock：调用方跑在 asyncio.to_thread 的线程里。
_model_lock = threading.Lock()
# 模型加载状态（防无限挂起）：真正的加载（含首次下载）放在后台 daemon 线程，
# 调用方最多等 settings.whisper_load_timeout_seconds；超时抛错并记住失败原因，
# 冷却期内后续任务快速失败，不再反复起新的下载线程。
_model_state_lock = threading.Lock()
_model_loader: threading.Thread | None = None
_model_loader_started_at: float = 0.0
_model_load_error: str = ""
_model_load_error_at: float = 0.0

_infer_lock = threading.Lock()
_infer_sem: threading.Semaphore | None = None


def _infer_slots() -> threading.Semaphore:
    """限制同时进行的 whisper 推理数（默认 1）。

    8 核机器上 medium/int8 自己就会吃掉所有核，两个槽同时推理不是「并行」而是
    「互相拖慢 + 内存翻倍」。2026-12-08 NAS 实测：两个 110 分钟视频同时转录，
    主机 swap 用了 2.9/4GB，反而比单跑更慢（单任务 421 分钟）。串行既省内存也更快。
    """
    global _infer_sem
    if _infer_sem is None:
        with _infer_lock:
            if _infer_sem is None:
                _infer_sem = threading.Semaphore(max(1, settings.transcribe_parallel))
    return _infer_sem


def _resolve_device(device: str) -> tuple[str, str]:
    """auto 时探测有无 CUDA，返回 (device, compute_type)。"""
    if device != "auto":
        return device, settings.whisper_compute_type
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", "float16"
    except Exception:
        pass
    return "cpu", "int8"


def _model_cache_root() -> Path:
    """whisper 模型缓存根目录：配置优先，否则 ``data_dir/whisper-models``。

    容器里 data_dir=/data 是持久卷；放在这里升级重建容器不会再丢模型。
    """
    raw = (settings.whisper_model_dir or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(settings.data_dir) / "whisper-models"


#: 内置的模型名 → HF repo 映射，与 faster_whisper.utils._MODELS 同步。
#: 本模块在快速/测试环境可能没装 faster_whisper（可选 extra），不能把解析本地缓存
#: 好模型的能力绑死在它可导入上——那样缓存里明明有模型仍会走网络下载。
_BUILTIN_MODEL_REPOS = {
    "tiny.en": "Systran/faster-whisper-tiny.en",
    "tiny": "Systran/faster-whisper-tiny",
    "base.en": "Systran/faster-whisper-base.en",
    "base": "Systran/faster-whisper-base",
    "small.en": "Systran/faster-whisper-small.en",
    "small": "Systran/faster-whisper-small",
    "medium.en": "Systran/faster-whisper-medium.en",
    "medium": "Systran/faster-whisper-medium",
    "large-v1": "Systran/faster-whisper-large-v1",
    "large-v2": "Systran/faster-whisper-large-v2",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large": "Systran/faster-whisper-large-v3",
    "distil-large-v2": "Systran/faster-distil-whisper-large-v2",
    "distil-medium.en": "Systran/faster-distil-whisper-medium.en",
    "distil-small.en": "Systran/faster-distil-whisper-small.en",
    "distil-large-v3": "Systran/faster-distil-whisper-large-v3",
    "distil-large-v3.5": "distil-whisper/distil-large-v3.5-ct2",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}


def _resolve_local_model_path(model_name: str, cache_root: Path) -> str | None:
    """在缓存目录里找已下载好的模型快照目录；没有返回 None（需要下载）。

    - ``model_name`` 本身是本地目录（含 model.bin）→ 直接用；
    - 否则按 HF 缓存布局 ``models--{owner}--{name}/snapshots/{rev}/model.bin`` 查找。
      找到就把快照目录直接交给 WhisperModel（``os.path.isdir`` 分支），完全不碰网络。
    """
    direct = Path(model_name).expanduser()
    if direct.is_dir() and (direct / "model.bin").is_file():
        return str(direct)
    repo_id: str | None = None
    try:
        from faster_whisper.utils import _MODELS

        repo_id = _MODELS.get(model_name)
    except Exception:  # noqa: BLE001 映射表拿不到就用内置表
        repo_id = None
    if not repo_id:
        repo_id = _BUILTIN_MODEL_REPOS.get(model_name)
    if not repo_id and "/" in model_name:
        repo_id = model_name
    if not repo_id:
        return None
    snapshots = cache_root / f"models--{repo_id.replace('/', '--')}" / "snapshots"
    if not snapshots.is_dir():
        return None
    for snap in sorted(snapshots.iterdir()):
        model_bin = snap / "model.bin"
        try:
            if model_bin.is_file() and model_bin.stat().st_size > 1_000_000:
                return str(snap)
        except OSError:
            continue
    return None


def _load_model(model_name: str, device: str):
    global _model, _model_key
    global _model_loader, _model_loader_started_at, _model_load_error, _model_load_error_at
    dev, compute = _resolve_device(device)
    key = (model_name, dev, compute)
    if _model is not None and _model_key == key:
        return _model
    timeout = max(1.0, float(settings.whisper_load_timeout_seconds or 600))
    with _model_state_lock:
        if _model is not None and _model_key == key:
            return _model
        now = time.monotonic()
        if _model_load_error and now - _model_load_error_at < timeout:
            # 上一次加载还在超时冷却期内（后台线程可能仍挂住）：快速失败
            raise RuntimeError(_model_load_error)
        loader = _model_loader
        if loader is None or not loader.is_alive():
            _model_load_error = ""
            _model_loader_started_at = now

            def _do_load() -> None:
                global _model, _model_key, _model_load_error, _model_load_error_at
                try:
                    # 双检锁：无锁快路径已在外层做过，这里排队时再确认一次，
                    # 并发进来的第二个线程不会重复加载同一份权重。
                    with _model_lock:
                        if _model is not None and _model_key == key:
                            return
                        from faster_whisper import WhisperModel

                        cache_root = _model_cache_root()
                        cache_root.mkdir(parents=True, exist_ok=True)
                        local_path = _resolve_local_model_path(model_name, cache_root)
                        if local_path:
                            logger.info(
                                "加载 whisper 模型 %s（本地缓存 %s, device=%s compute=%s）",
                                model_name, local_path, dev, compute,
                            )
                            model = WhisperModel(local_path, device=dev, compute_type=compute)
                        else:
                            logger.info(
                                "加载 whisper 模型 %s（缓存目录 %s 无本地模型，开始下载, device=%s compute=%s）",
                                model_name, cache_root, dev, compute,
                            )
                            model = WhisperModel(
                                model_name,
                                device=dev,
                                compute_type=compute,
                                download_root=str(cache_root),
                            )
                        _model = model
                        _model_key = key
                except BaseException as exc:  # noqa: BLE001 失败原因留给下一次调用
                    with _model_state_lock:
                        _model_load_error = (
                            f"whisper 模型 {model_name} 加载失败: {str(exc)[:240]}"
                        )
                        _model_load_error_at = time.monotonic()

            loader = threading.Thread(target=_do_load, name="whisper-model-loader", daemon=True)
            _model_loader = loader
            loader.start()
    # 等待加载（含首次下载）完成；超时快速失败，不把 heavy 车道无限占死。
    remaining = timeout - (time.monotonic() - _model_loader_started_at)
    loader.join(timeout=max(0.1, remaining))
    if loader.is_alive():
        message = (
            f"whisper 模型 {model_name} 加载超时（{timeout:g} 秒）：首次使用需要把模型下载到 "
            f"{_model_cache_root()}，当前网络不可达或下载卡住。请检查出站网络，"
            f"或把模型目录（含 model.bin）预置到该缓存目录后重启 worker。"
        )
        with _model_state_lock:
            _model_load_error = message
            _model_load_error_at = time.monotonic()
        raise RuntimeError(message)
    if _model is not None and _model_key == key:
        return _model
    with _model_state_lock:
        reason = _model_load_error
    raise RuntimeError(reason or f"whisper 模型 {model_name} 加载失败（未知原因）")


#: 读取 s16le 原始音频的块大小（偶数，保证 s16 样本对齐）。
_PCM_BLOCK_BYTES = 8 * 1024 * 1024
#: ffmpeg 解码超时（秒）。110 分钟音频解码只需几十秒，给足余量但不无限挂起。
_DECODE_TIMEOUT_SECONDS = 900


async def _decode_audio(media_path: str) -> "np.ndarray":
    """用 ffmpeg 把音轨解成 16kHz 单声道 float32 数组，直接喂给 faster-whisper。

    为什么要自己解：faster-whisper 1.2.1 的 ``decode_audio`` 调
    ``av.open(..., metadata_errors="ignore")``，这个参数在当前安装的 PyAV 19
    里已被移除，任何路径（连 wav 文件）都会抛
    ``TypeError: open() got an unexpected keyword argument 'metadata_errors'``——
    **所有转录都会失败**。``WhisperModel.transcribe`` 只有收到 numpy 数组时
    才跳过 ``decode_audio``，所以这里直接把音频解成数组。

    16kHz 单声道是 Whisper 的原生采样率；用 s16le 读出再除以 32768 得到
    float32，与库内部 ``decode_audio`` 的转换方式一致。

    实现：ffmpeg 经 ``proc.run_tool`` 异步运行、带超时和取消（杀进程组），
    输出直接重定向到临时文件而不是管道一次性读进内存；随后在线程里按 8MB
    块把 s16le 转成 float32。旧实现同步 ``subprocess.Popen`` 读管道，会冻结
    worker 的整个事件循环（其它车道全部停摆），也没有超时。
    """
    from app.core import proc
    from app.core.workspace import JobWorkspace

    with JobWorkspace(prefix="transcribe-") as ws:
        raw_path = ws.file("audio.s16le")
        err_path = ws.file("ffmpeg.err")
        res = await proc.run_tool(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                "-i", media_path,
                "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-acodec", "pcm_s16le",
                "-",
            ],
            timeout=_DECODE_TIMEOUT_SECONDS,
            stdout_path=raw_path,
            stderr_path=err_path,
        )
        if res.timed_out:
            raise RuntimeError(f"解码音频失败: ffmpeg 超时（{_DECODE_TIMEOUT_SECONDS} 秒）")
        if res.returncode != 0:
            try:
                stderr = err_path.read_text("utf-8", errors="replace")
            except OSError:
                stderr = ""
            if _is_no_audio_ffmpeg_error(stderr):
                raise NoAudioContentError("ffmpeg 未在文件中找到音频流")
            tail = (stderr or "ffmpeg failed").strip().splitlines()[-2:]
            raise RuntimeError("解码音频失败: " + " | ".join(tail))
        size = raw_path.stat().st_size if raw_path.exists() else 0
        if size < 2:
            raise NoAudioContentError("ffmpeg 没有输出音频数据")
        return await asyncio.to_thread(_read_pcm_float32, raw_path)


def _read_pcm_float32(raw_path: Path):
    """把 s16le 原始文件按块转换成 [-1, 1) 的 float32 数组。

    分块读：110 分钟音频的原始字节约 211MB，一次性读入再 astype 会同时驻留
    「bytes + float32」两份（633MB/任务），按 8MB 块读峰值只多一块。
    """
    import numpy as np

    chunks: list["np.ndarray"] = []
    block_bytes = _PCM_BLOCK_BYTES - (_PCM_BLOCK_BYTES % 2)
    with open(raw_path, "rb") as fh:
        while True:
            block = fh.read(block_bytes)
            if not block:
                break
            # 块边界可能落在 s16 样本中间，多出来的奇数字节留到下一块再拼。
            if len(block) % 2:
                nxt = fh.read(1)
                if nxt:
                    block += nxt
                else:
                    block = block[:-1]
            if block:
                chunks.append(np.frombuffer(block, dtype=np.int16).astype(np.float32))
    if not chunks:
        raise NoAudioContentError("ffmpeg 没有输出音频数据")
    # 拼接后**原地**归一：`audio = audio / 32768.0` 会再复制一整份。
    audio = chunks[0] if len(chunks) == 1 else np.concatenate(chunks)
    del chunks
    np.divide(audio, 32768.0, out=audio)
    return audio


def _transcribe_audio_sync(audio, options: dict) -> dict:
    """在线程池里加载模型并转录（纯 CPU，不能占用事件循环）。"""
    model_name = options.get("model") or settings.whisper_model
    device = options.get("device") or settings.whisper_device
    model = _load_model(model_name, device)
    return _run_model(model, model_name, audio, options)


def _run_model(model, model_name: str, audio, options: dict) -> dict:
    """转录整段音频。长音频按窗口切开逐个送进模型。

    **为什么不能整段直接喂**（2026-12-08 NAS，v1.0.28 仍 OOM 的真根因）：
    faster-whisper 1.2.1 的 ``transcribe`` 内部做三件与音频等长的事——
    ``collect_chunks`` 把整段切成块列表（一份完整拷贝）、
    ``feature_extractor`` 对**全部**块算 mel 特征并存成 list、
    再把这些特征一次性喂给 CTranslate2。110 分钟音频（6600s）实测：
    音频 422MB + 分块 422MB + 特征 ~420MB ≈ 1.26GB，**与视频长短成正比**。
    两个槽同时跑再加两份模型权重，8GB 机器必然被内核 OOM 杀掉。

    按窗口切开后，库内部那三份只与窗口长度有关，与视频总长脱钩。
    代价是窗口边界处的上下文损失——用较短的重叠区补偿，并丢弃重叠段以避免重复文本。
    """
    window = max(60, settings.transcribe_window_seconds)
    overlap = max(0, min(settings.transcribe_overlap_seconds, window // 2))
    sample_rate = 16000
    step = window * sample_rate
    pad = overlap * sample_rate

    total = len(audio)
    if total <= step + pad:
        # 短视频（含绝大多数素材）走单次路径，行为和以前完全一致。
        return _run_window(model, model_name, audio, options, offset=0.0)

    seg_list: list[dict] = []
    texts: list[str] = []
    language = ""
    pos = 0
    while pos < total:
        # 窗口往**前**多取 overlap 秒作为上下文：边界最易出错的地方是「窗口开头」，
        # 直接从句首切会让模型看不到上一句的尾巴。多给的这段只用于理解，
        # 其输出落在 [pos, pos+window) 之外，下面按时间戳丢弃，不会重复转录。
        lead = min(pad, pos)
        chunk = audio[pos - lead : pos + step]
        # 语言只在第一个窗口检测，之后复用。
        # ``transcribe`` 内部在 language=None 时会先跑一遍 VAD、再跑编码器做语种识别
        # （faster_whisper/transcribe.py:1780 起）。每个窗口都做一次纯属浪费——
        # 同一段视频不会中途换语种，而 110 分钟视频有 22 个窗口。NAS 实测（16 分钟
        # 视频）不改这一条时要跑 45 分钟以上，改动后窗口数不再乘上检测开销。
        window_options = options
        if language and not options.get("language"):
            window_options = {**options, "language": language}
        piece = _run_window(
            model, model_name, chunk, window_options, offset=(pos - lead) / sample_rate
        )
        language = language or piece["language"]
        start_s = pos / sample_rate
        cutoff = start_s + window
        is_last = pos + step >= total
        for seg in piece["segments"]:
            # 前置上下文区的输出丢弃（已由上一窗口交付），保证每段只出现一次。
            if seg["start"] < start_s:
                continue
            if seg["start"] >= cutoff and not is_last:
                continue
            seg_list.append(seg)
            texts.append(seg["text"])
        pos += step
    return {
        "language": language or "unknown",
        "model": model_name,
        "segments": seg_list,
        "full_text": "\n".join(texts),
    }


def _run_window(model, model_name: str, audio, options: dict, *, offset: float) -> dict:
    """在单个窗口上跑一次 ``transcribe``，并把时间戳平移回全局坐标。"""
    with _infer_slots():
        segments, info = model.transcribe(
            audio,
            language=options.get("language"),
            word_timestamps=options.get("word_timestamps", False),
            vad_filter=options.get("vad_filter", True),
        )
        seg_list = []
        texts = []
        for seg in segments:
            seg_list.append(
                {
                    "start": round(seg.start + offset, 2),
                    "end": round(seg.end + offset, 2),
                    "text": seg.text.strip(),
                }
            )
            texts.append(seg.text.strip())
    return {
        "language": info.language,
        "model": model_name,
        "segments": seg_list,
        "full_text": "\n".join(texts),
    }


async def transcribe(media_path: str, options: dict | None = None) -> dict:
    """异步入口：ffmpeg 解码走 proc.run_tool（可超时/取消），模型推理丢线程池。

    返回结构固定包含 ``no_speech`` / ``no_speech_reason``：

    - 文件没有音轨或音轨为空 → ``no_speech=True, no_speech_reason="no_audio"``；
    - 有音轨但 Whisper/VAD 没有产出任何文本 → ``no_speech=True,
      no_speech_reason="no_speech"``；
    - 其余真正的解码失败（ffmpeg 非零且不是「无音频流」）仍抛异常，保持失败语义。
    """
    if not Path(media_path).exists():
        raise FileNotFoundError(f"待转录文件不存在: {media_path}")
    try:
        audio = await _decode_audio(media_path)
    except NoAudioContentError:
        logger.info("素材没有可解码的音频流，标记为无人声: %s", media_path)
        return _no_speech_result(SKIP_REASON_NO_AUDIO)
    result = await asyncio.to_thread(_transcribe_audio_sync, audio, options or {})
    no_speech = not (result.get("full_text") or "").strip()
    result["no_speech"] = no_speech
    result["no_speech_reason"] = SKIP_REASON_NO_SPEECH if no_speech else ""
    if no_speech:
        result["full_text"] = ""
        result["segments"] = result.get("segments") or []
    return result

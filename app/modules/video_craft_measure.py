"""视频轨确定性测量：ffprobe 元数据 / PySceneDetect 镜头切分 / 视听信号 / 节拍。

为什么单独一层：模型工艺拆解（镜头景别、转场、剪辑手法）需要一张**后端先算好**
的镜头测量表作为锚点——``shots[]`` 必须逐一覆盖这里的 ``shot_id``，时间不能
凭空编，节奏类数字（镜头数/平均镜长/切点密度/卡点比）也只由这里算。

红线：
- 解析函数是纯函数（拿 CLI/ffmpeg 的文本输出做输入），可单测、不依赖外部进程；
- 外部工具只经 ``app.core.proc.run_tool`` 异步调用，不在事件循环里同步阻塞；
- 每路测量失败都降级并记入 ``errors[]``（Scenedetect → scdet 切点合成镜头；
  librosa 缺失 → 标 ``available: false``），不因单一测量失败拖垮整条视频；
- 视频轨的节拍分析需要可选依赖 ``librosa``（extra ``audio``），缺失时明确降级。
"""

from __future__ import annotations

import asyncio
import csv
import importlib.util
import io
import json
import logging
import shutil
import sys
from pathlib import Path
from typing import Any

from app.core import proc
from app.core.workspace import JobWorkspace
from app.modules import video_signals

logger = logging.getLogger("platform.video_craft_measure")

SCENEDETECT_TIMEOUT_SECONDS = 600
FFPROBE_TIMEOUT_SECONDS = 30
BEAT_TIMEOUT_SECONDS = 600
BEAT_SAMPLE_RATE = 16000
#: 一个切点离节拍点多少秒以内算「卡点」。
BEAT_TOLERANCE_SECONDS = 0.12
#: 节拍节奏强度门槛：onset 包络在推定 BPM 周期上的归一化自相关低于该值时，
#: 视为没有稳定节拍（纯口播/静音），不输出 ``cut_on_beat_ratio``，避免随机命中
#: 被当成「卡点」（P2.1 实验 3：纯口播在 ±0.12s 容差下的随机命中率就有 0.4~0.5）。
BEAT_MIN_TEMPO_STRENGTH = 0.2
#: 镜头检测配置（P2.1 精度实验校准后固定；改动会改变 source_hash 触发重算）。
#: 10 条真实视频（口播/PPT 讲解/剧情/快剪 MV/vlog）对比 detect-content 默认阈值 27、
#: -t 20、-t 35 与 detect-adaptive 后选定 detect-adaptive（默认 threshold=3.0、
#: min-content-val=15.0）：detect-content 27 在口播+PPT 交替的视频上大量漏切
#: （54 号只切 5 处、人工核对实际 11 处；83 号漏 2 处；52/81 也漏切），-t 35 更漏；
#: detect-adaptive 在人工核对的 52/54/81/83 上全中，80 号与默认阈值各 1 个疑似误切，
#: MV/vlog 抽样切点也以 adaptive 的真实切换为主。
SCENEDETECT_DETECTOR = "detect-adaptive"
#: None 表示用检测器默认阈值（detect-adaptive 默认 adaptive_ratio 3.0）。
SCENEDETECT_THRESHOLD: float | None = None


# ============================================================
# 纯函数解析
# ============================================================


def _to_float(value: Any) -> float | None:
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN
        return None
    return num


def parse_scenedetect_csv(text: str) -> list[dict]:
    """解析 PySceneDetect ``list-scenes`` 输出的 CSV，返回 ``[{start,end,duration}]``。

    默认输出有两行表头：第一行 ``Timecode List:,...``，第二行是列名
    （``Scene Number,Start Frame,Start Timecode,Start Time (seconds),...,End Time (seconds),...``）。
    这里按列名定位 ``Start Time (seconds)`` / ``End Time (seconds)``，对缺首行、
    多空行、CRLF 都容错；无法解析的行跳过。
    """
    if not isinstance(text, str) or not text.strip():
        return []
    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader if row and any(cell.strip() for cell in row)]
    header_index = None
    start_col = end_col = None
    for idx, row in enumerate(rows):
        lowered = [cell.strip().lower() for cell in row]
        if "scene number" in lowered and any("start time" in c for c in lowered):
            header_index = idx
            for col, cell in enumerate(lowered):
                if cell.startswith("start time") and "seconds" in cell:
                    start_col = col
                elif cell.startswith("end time") and "seconds" in cell:
                    end_col = col
            break
    if header_index is None or start_col is None or end_col is None:
        return []
    shots: list[dict] = []
    for row in rows[header_index + 1 :]:
        if len(row) <= max(start_col, end_col):
            continue
        start = _to_float(row[start_col])
        end = _to_float(row[end_col])
        if start is None or end is None:
            continue
        if start < 0:
            start = 0.0
        if end <= start:
            continue
        shots.append(
            {
                "start": round(start, 3),
                "end": round(end, 3),
                "duration": round(end - start, 3),
            }
        )
    shots.sort(key=lambda item: item["start"])
    return shots


def compute_shot_stats(shots: list[dict]) -> dict:
    """镜头统计：数量/平均镜长/切点密度/最长最短/时长分布/开场镜头数/切点时刻。"""
    valid: list[dict] = []
    for shot in shots or []:
        if not isinstance(shot, dict):
            continue
        start = _to_float(shot.get("start"))
        end = _to_float(shot.get("end"))
        if start is None or end is None or end <= start:
            continue
        valid.append({"start": max(0.0, start), "end": end, "duration": end - max(0.0, start)})
    valid.sort(key=lambda item: item["start"])
    histogram = {"le_1s": 0, "1_3s": 0, "3_6s": 0, "gt_6s": 0}
    for item in valid:
        dur = item["duration"]
        if dur <= 1.0:
            histogram["le_1s"] += 1
        elif dur <= 3.0:
            histogram["1_3s"] += 1
        elif dur <= 6.0:
            histogram["3_6s"] += 1
        else:
            histogram["gt_6s"] += 1
    count = len(valid)
    if count == 0:
        return {
            "shot_count": 0,
            "avg_shot_length_sec": None,
            "cuts_per_minute": None,
            "longest_shot_sec": None,
            "shortest_shot_sec": None,
            "histogram": histogram,
            "opening_3s_shot_count": 0,
            "opening_5s_shot_count": 0,
            "cut_times": [],
        }
    total = sum(item["duration"] for item in valid)
    durations = [item["duration"] for item in valid]
    cuts = max(0, count - 1)
    return {
        "shot_count": count,
        "avg_shot_length_sec": round(total / count, 2),
        "cuts_per_minute": round(cuts / total * 60.0, 2) if total > 0 else None,
        "longest_shot_sec": round(max(durations), 2),
        "shortest_shot_sec": round(min(durations), 2),
        "histogram": histogram,
        "opening_3s_shot_count": sum(1 for item in valid if item["start"] < 3.0),
        "opening_5s_shot_count": sum(1 for item in valid if item["start"] < 5.0),
        "cut_times": [round(item["start"], 3) for item in valid[1:]],
    }


def parse_ffprobe_json(text: str) -> dict:
    """解析 ffprobe ``-of json`` 输出，返回时长/帧率/宽高/是否有音轨。"""
    out: dict[str, Any] = {
        "duration_sec": None,
        "fps": None,
        "width": None,
        "height": None,
        "has_audio": False,
    }
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return out
    if not isinstance(data, dict):
        return out
    fmt = data.get("format") or {}
    if isinstance(fmt, dict):
        out["duration_sec"] = _to_float(fmt.get("duration"))
    streams = data.get("streams") or []
    if not isinstance(streams, list):
        streams = []
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        codec_type = stream.get("codec_type")
        if codec_type == "audio":
            out["has_audio"] = True
        elif codec_type == "video" and out["width"] is None:
            width = _to_float(stream.get("width"))
            height = _to_float(stream.get("height"))
            if width:
                out["width"] = int(width)
            if height:
                out["height"] = int(height)
            fps = _parse_rate(stream.get("avg_frame_rate")) or _parse_rate(stream.get("r_frame_rate"))
            if fps:
                out["fps"] = round(fps, 3)
    if out["duration_sec"] is None:
        # 有些容器只有流时长
        for stream in streams:
            if isinstance(stream, dict):
                dur = _to_float(stream.get("duration"))
                if dur is not None:
                    out["duration_sec"] = dur
                    break
    return out


def _parse_rate(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if "/" in text:
        num_s, _, den_s = text.partition("/")
        num, den = _to_float(num_s), _to_float(den_s)
        if num is None or den is None or den <= 0:
            return None
        return num / den
    return _to_float(text)


def parse_beat_result(
    *,
    bpm: Any,
    beat_times: list[float],
    cut_times: list[float],
    tolerance: float = BEAT_TOLERANCE_SECONDS,
    tempo_strength: float | None = None,
    min_tempo_strength: float = BEAT_MIN_TEMPO_STRENGTH,
) -> dict:
    """汇总节拍分析结果：bpm、节拍数、切点踩在节拍上的比例。

    ``tempo_strength`` 给出 onset 包络在推定 BPM 周期上的归一化自相关：
    低于 ``min_tempo_strength``（或没有节拍点）视为「没有稳定节拍」，
    ``cut_on_beat_ratio`` 置为 None 并写明 ``reason``，不把随机命中当卡点。
    """
    beats = sorted(t for t in (_to_float(x) for x in (beat_times or [])) if t is not None and t >= 0)
    cuts = [t for t in (_to_float(x) for x in (cut_times or [])) if t is not None and t > 0]
    ratio: float | None = None
    if cuts:
        if beats:
            tol = max(0.0, float(tolerance))
            on_beat = 0
            for cut in cuts:
                # 二分查找最近的节拍点
                lo, hi = 0, len(beats) - 1
                nearest = min(
                    abs(beats[0] - cut), abs(beats[-1] - cut)
                )
                while lo <= hi:
                    mid = (lo + hi) // 2
                    nearest = min(nearest, abs(beats[mid] - cut))
                    if beats[mid] < cut:
                        lo = mid + 1
                    else:
                        hi = mid - 1
                if nearest <= tol:
                    on_beat += 1
            ratio = round(on_beat / len(cuts), 3)
        else:
            ratio = 0.0

    strength_val = _to_float(tempo_strength) if tempo_strength is not None else None
    rhythm_detected = True
    reason = ""
    if strength_val is not None:
        if not beats:
            rhythm_detected = False
            reason = "未检测到节拍"
        elif strength_val < float(min_tempo_strength):
            rhythm_detected = False
            reason = (
                f"未检测到稳定节拍（节奏强度 {strength_val:.3f} < {float(min_tempo_strength):g}）"
            )
        if not rhythm_detected:
            ratio = None

    bpm_val = _to_float(bpm)
    out = {
        "available": True,
        "bpm": round(bpm_val, 2) if bpm_val is not None else None,
        "beat_count": len(beats),
        "beat_times": [round(t, 3) for t in beats[:200]],
        "cut_on_beat_ratio": ratio,
        "tolerance_sec": tolerance,
    }
    if strength_val is not None:
        out["tempo_strength"] = round(strength_val, 3)
        out["rhythm_detected"] = rhythm_detected
    if reason:
        out["reason"] = reason
    return out


# ============================================================
# 外部工具（异步，经 proc.run_tool）
# ============================================================


def _scenedetect_executable() -> str | None:
    found = shutil.which("scenedetect")
    if found:
        return found
    # 虚拟环境里的 python 常是符号链接（.venv/bin/python -> /usr/bin/python3.12），
    # 不能 resolve()，否则会去系统的 /usr/bin 找而漏掉 venv/bin/scenedetect。
    for base in (Path(sys.executable).parent, Path(sys.prefix) / "bin"):
        candidate = base / "scenedetect"
        if candidate.exists():
            return str(candidate)
    return None


async def run_scenedetect(video_path: str, work_dir: Path) -> list[dict]:
    """调用 PySceneDetect CLI 做内容感知镜头切分，返回镜头表；失败抛 RuntimeError。"""
    exe = _scenedetect_executable()
    if not exe:
        raise RuntimeError("scenedetect 未安装")
    work_dir.mkdir(parents=True, exist_ok=True)
    csv_path = work_dir / "scenes.csv"
    if csv_path.exists():
        csv_path.unlink()
    threshold_args: list[str] = []
    if SCENEDETECT_THRESHOLD is not None:
        threshold_args = ["-t", f"{float(SCENEDETECT_THRESHOLD):g}"]
    res = await proc.run_tool(
        [
            exe,
            "-i",
            str(video_path),
            SCENEDETECT_DETECTOR,
            *threshold_args,
            "list-scenes",
            "-o",
            str(work_dir),
            "-f",
            "scenes.csv",
            "-q",
        ],
        timeout=SCENEDETECT_TIMEOUT_SECONDS,
    )
    if res.timed_out:
        raise RuntimeError(f"scenedetect 超时（{SCENEDETECT_TIMEOUT_SECONDS} 秒）")
    if res.returncode != 0:
        raise RuntimeError(f"scenedetect 失败（exit={res.returncode}）：{res.tail(200)}")
    if not csv_path.exists():
        raise RuntimeError("scenedetect 未生成镜头表 CSV")
    shots = parse_scenedetect_csv(csv_path.read_text("utf-8", errors="replace"))
    if not shots:
        raise RuntimeError("scenedetect 输出为空或无法解析")
    return shots


async def _run_ffprobe(video_path: str) -> dict:
    try:
        res = await proc.run_tool(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate,duration",
                "-of",
                "json",
                str(video_path),
            ],
            timeout=FFPROBE_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 缺 ffprobe 等情况降级
        raise RuntimeError(f"ffprobe 调用失败: {exc}") from exc
    if not res.ok:
        raise RuntimeError(f"ffprobe 失败（exit={res.returncode}）：{res.tail(200)}")
    return parse_ffprobe_json(res.stdout)


def _librosa_available() -> bool:
    return importlib.util.find_spec("librosa") is not None


def _tempo_strength(
    onset_env: Any, *, sr: int, bpm: float | None, hop_length: int = 512
) -> float:
    """onset 包络在推定 BPM 周期（帧滞后 = 60/bpm）上的归一化自相关。

    有稳定节奏（BGM/鼓点）时明显为正；纯口播接近 0。样本太少/非有限值返回 0。
    """
    import numpy as np

    if bpm is None or bpm <= 0:
        return 0.0
    lag = int(round(60.0 / float(bpm) * sr / hop_length))
    values = np.asarray(onset_env, dtype=float)
    if lag <= 0 or lag >= len(values) - 2:
        return 0.0
    a = values[:-lag]
    b = values[lag:]
    if float(a.std()) <= 1e-9 or float(b.std()) <= 1e-9:
        return 0.0
    corr = float(np.corrcoef(a, b)[0, 1])
    if corr != corr:  # NaN
        return 0.0
    return corr


def _librosa_beat_analysis(wav_path: str, cut_times: list[float]) -> dict:
    import librosa  # 延迟导入：可选依赖
    import numpy as np

    y, sr = librosa.load(wav_path, sr=BEAT_SAMPLE_RATE, mono=True)
    if y is None or len(y) == 0:
        return {"available": False, "reason": "音频为空"}
    hop_length = 512
    onset_env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop_length)
    tempo, beats = librosa.beat.beat_track(y=y, sr=sr, hop_length=hop_length)
    beat_times = librosa.frames_to_time(beats, sr=sr, hop_length=hop_length).tolist()
    tempo_arr = np.atleast_1d(tempo)
    bpm = float(tempo_arr[0]) if tempo_arr.size else None
    strength = _tempo_strength(onset_env, sr=sr, bpm=bpm, hop_length=hop_length)
    return parse_beat_result(
        bpm=bpm, beat_times=beat_times, cut_times=cut_times, tempo_strength=strength
    )


async def _detect_beat(video_path: str, work_dir: Path, cut_times: list[float]) -> dict:
    """抽 16k 单声道 wav 后用 librosa 做节拍分析；任何缺失/失败都降级。"""
    if not _librosa_available():
        return {"available": False, "reason": "librosa 未安装（可选 extra: audio）"}
    if not shutil.which("ffmpeg"):
        return {"available": False, "reason": "ffmpeg 不可用"}
    wav_path = work_dir / "beat-16k.wav"
    try:
        res = await proc.run_tool(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(BEAT_SAMPLE_RATE),
                str(wav_path),
            ],
            timeout=BEAT_TIMEOUT_SECONDS,
        )
        if not res.ok or not wav_path.exists() or wav_path.stat().st_size <= 44:
            reason = (res.tail(160) if not res.ok else "抽出的音频为空")
            return {"available": False, "reason": reason or "抽音频失败"}
        return await asyncio.to_thread(_librosa_beat_analysis, str(wav_path), cut_times)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 节拍是增强项
        return {"available": False, "reason": f"节拍分析失败: {exc}"[:200]}
    finally:
        try:
            if wav_path.exists():
                wav_path.unlink()
        except OSError:
            pass


def shots_from_cuts(cut_times: list[float], duration: float) -> list[dict]:
    """把切点时刻合成为连续镜头表（Scenedetect 不可用时的降级来源）。"""
    if duration <= 0:
        return []
    bounds = [0.0]
    for t in sorted(_to_float(x) or 0.0 for x in cut_times or []):
        if 0.05 < t < duration - 0.05 and t - bounds[-1] > 0.05:
            bounds.append(t)
    if duration - bounds[-1] > 0.05:
        bounds.append(duration)
    else:
        bounds[-1] = duration
    shots: list[dict] = []
    for start, end in zip(bounds, bounds[1:]):
        if end > start:
            shots.append(
                {
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "duration": round(end - start, 3),
                }
            )
    return shots


def _assign_shot_ids(shots: list[dict]) -> list[dict]:
    out: list[dict] = []
    for idx, shot in enumerate(shots):
        out.append(
            {
                "shot_id": f"s{idx + 1}",
                "start": round(float(shot["start"]), 3),
                "end": round(float(shot["end"]), 3),
                "duration": round(float(shot["end"]) - float(shot["start"]), 3),
            }
        )
    return out


async def collect_measurements(
    video_path: str,
    *,
    transcript_text: str = "",
    work_dir: Path | None = None,
) -> dict:
    """采集一条视频的全部确定性测量，返回可直接落库/进提示词的测量字典。

    返回字段：``duration_sec, fps, width, height, has_audio, shot_source, shots,
    shot_stats, loudness, motion, beat, speech, errors``。
    """
    path = Path(video_path)
    errors: list[str] = []
    owned_workspace: JobWorkspace | None = None
    if work_dir is None:
        owned_workspace = JobWorkspace(prefix="craft-measure-")
        tmp_dir = owned_workspace.ensure()
    else:
        tmp_dir = Path(work_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        # 1) ffprobe 元数据
        meta: dict[str, Any] = {
            "duration_sec": None,
            "fps": None,
            "width": None,
            "height": None,
            "has_audio": False,
        }
        try:
            meta = await _run_ffprobe(str(path))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"ffprobe 失败: {exc}"[:200])

        # 2) 视听信号（响度/切点/运动），复用于 fallback 与节拍
        signals = await video_signals.collect_signals(
            str(path), duration=meta.get("duration_sec") or None
        )
        errors.extend(signals.errors)

        has_audio = bool(meta.get("has_audio")) or bool(signals.loudness_curve)
        duration = meta.get("duration_sec") or signals.duration or 0.0

        # 3) 镜头：Scenedetect 优先，失败用 scdet 切点合成
        shots: list[dict] = []
        shot_source = "none"
        try:
            shots = await run_scenedetect(str(path), tmp_dir)
            shot_source = "scenedetect"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"scenedetect 失败，降级为 scdet 切点: {exc}"[:240])
            shots = shots_from_cuts(signals.cut_times, duration)
            if shots:
                shot_source = "scdet_fallback"
        if not shots and signals.cut_times and duration > 0:
            shots = shots_from_cuts(signals.cut_times, duration)
            if shots:
                shot_source = "scdet_fallback"
        if not shots and duration > 0:
            shots = [{"start": 0.0, "end": round(duration, 3), "duration": round(duration, 3)}]
            shot_source = shot_source if shot_source != "none" else "single_shot"
        shots = _assign_shot_ids(shots)
        if not duration and shots:
            duration = max(float(s["end"]) for s in shots)
        shot_stats = compute_shot_stats(shots)

        # 4) 响度 / 运动摘要
        clean_loud = [
            v for v in signals.loudness_curve if v == v and v > video_signals.SILENCE_FLOOR
        ]
        loudness = {
            "available": bool(clean_loud),
            "peak_count": len(signals.loud_peaks),
            "peaks": [
                {"start": round(r.start, 2), "end": round(r.end, 2), "score": round(r.score, 2)}
                for r in signals.loud_peaks
            ],
            "median": round(sorted(clean_loud)[len(clean_loud) // 2], 2) if clean_loud else None,
            "max": round(max(clean_loud), 2) if clean_loud else None,
        }
        motion_curve = signals.motion_curve or []
        motion = {
            "available": bool(motion_curve),
            "peak_count": len(signals.motion_peaks),
            "peaks": [
                {"start": round(r.start, 2), "end": round(r.end, 2), "score": round(r.score, 3)}
                for r in signals.motion_peaks
            ],
            "max": round(max(motion_curve), 3) if motion_curve else None,
        }

        # 5) 节拍（可选）
        if signals.duration or duration:
            cut_times = [s["start"] for s in shots[1:]] or list(signals.cut_times)
            if has_audio and duration > 0:
                beat = await _detect_beat(str(path), tmp_dir, cut_times)
            else:
                beat = {"available": False, "reason": "无音轨"}
        else:
            beat = {"available": False, "reason": "无法确定时长"}

        speech = {
            "chars": len(transcript_text or ""),
            "chars_per_minute": (
                round(len(transcript_text or "") / duration * 60.0, 1)
                if duration > 0 and transcript_text
                else None
            ),
        }

        return {
            "duration_sec": round(float(duration), 3) if duration else 0.0,
            "fps": meta.get("fps"),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "has_audio": has_audio,
            "shot_source": shot_source,
            "shots": shots,
            "shot_stats": shot_stats,
            "loudness": loudness,
            "motion": motion,
            "beat": beat,
            "speech": speech,
            "errors": errors,
        }
    finally:
        if owned_workspace is not None:
            try:
                owned_workspace.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                logger.warning("清理测量临时目录失败", exc_info=True)

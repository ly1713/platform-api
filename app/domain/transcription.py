"""转录领域的内容事实状态：视频没有音轨 / 音轨里没有人声。

这些不是运行故障：ffmpeg 解不出音轨，或 Whisper 在音轨里找不到任何语音，
都是素材本身的内容事实。处理器、工作流、素材状态投影和前端必须用同一组
值，避免把「无人声」误报成红色失败、反复重试并点亮告警。
"""

from __future__ import annotations

#: 素材转录状态：转录流程已正常结束，但素材里没有人声/音轨可转录。
NO_SPEECH_STATUS = "no_speech"

#: 工作流步骤跳过原因：视频根本没有可解码的音轨（或音轨为空）。
SKIP_REASON_NO_AUDIO = "no_audio"

#: 工作流步骤跳过原因：有音轨，但 Whisper/VAD 没有检测到人声。
SKIP_REASON_NO_SPEECH = "no_speech"

TRANSCRIBE_SKIP_REASONS = frozenset({SKIP_REASON_NO_AUDIO, SKIP_REASON_NO_SPEECH})


def is_transcribe_content_skip(reason: str | None) -> bool:
    """该跳过原因是否表示「素材无人声/无音轨」这一内容事实。"""
    return (reason or "") in TRANSCRIBE_SKIP_REASONS

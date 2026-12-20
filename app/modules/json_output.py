"""模型结构化输出的统一 JSON 对象解析。

模型经常把 JSON 包进 Markdown 代码围栏，或在前后夹带解释文字。以前
breakdown / vision / understand_rollup / analysis 各写一份容错逻辑，新增调用方
又容易漏掉其中某一步，最后出现「非 JSON 也被当成成功」或同一种返回在不同步骤
表现不一致。这里只提供一个纯解析函数，返回 ``dict`` 或 ``None``；失败如何表达
（抛错 / 返回空对象 / 触发修复轮）由调用方按各自语义决定。
"""

from __future__ import annotations

import json
import re

_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")


def parse_json_object(text: object) -> dict | None:
    """容错提取一个 JSON 对象；拿不到合法对象时返回 ``None``。

    依次尝试：直接解析 -> 去 Markdown 代码围栏后解析 -> 截取最外层 ``{...}``。
    只接受 JSON 对象（``dict``），数组/标量/无效文本一律返回 ``None``。
    """
    if not isinstance(text, str):
        return None
    raw = text.strip()
    candidate = _FENCE_RE.sub("", raw).strip()
    for attempt in (raw, candidate):
        try:
            parsed = json.loads(attempt)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed

    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(candidate[start : end + 1])
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    return None


__all__ = ["parse_json_object"]

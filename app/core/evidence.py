"""两轨共用的证据与值归一化基础函数（纯函数，无 DB/IO）。

博主蒸馏的红线：每条结论都要带可校验证据（视频时间点/镜头 id/逐字引语；文章字符
区间/逐字引语）。视频轨与文章轨的契约各自独立，但「怎么算逐字命中」「时间怎么钳制」
「枚举未知值怎么归一」必须是同一套实现——否则同一条引语在两条轨道上一边通过一边
被拒，无法解释。

这里只放最底层的原语，不包含任何提示词或业务字段。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

_WS_RE = re.compile(r"\s+")
_INVISIBLE = {"​", "﻿", "⁠"}


def as_str(value: Any, *, limit: int | None = None) -> str:
    if isinstance(value, str):
        text = value.strip()
    elif value is None or isinstance(value, (dict, list, tuple, set, bool)):
        return ""
    else:
        text = str(value).strip()
    if limit is not None and len(text) > limit:
        return text[:limit]
    return text


def as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if text and text.lstrip("-").isdigit():
            return int(text)
    return None


def as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "1"):
            return True
        if low in ("false", "no", "0"):
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    return default


def as_list(value: Any) -> list:
    return list(value) if isinstance(value, list) else []


def as_dict(value: Any) -> dict:
    return dict(value) if isinstance(value, dict) else {}


def as_str_list(value: Any, *, limit: int = 40, item_limit: int = 300) -> list[str]:
    out: list[str] = []
    for item in as_list(value):
        text = as_str(item, limit=item_limit)
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def clamp_float(value: Any, low: float, high: float) -> tuple[float | None, bool]:
    """把数值钳制到 ``[low, high]``；返回 ``(值, 是否越界)``，非法值返回 ``(None, True)``。"""
    num = as_float(value)
    if num is None:
        return None, True
    if num < low:
        return low, True
    if num > high:
        return high, True
    return num, False


def normalize_enum(
    value: Any, allowed: Iterable[str], *, default: str = "其他"
) -> tuple[str, bool]:
    """枚举归一：命中返回原值；未知值返回 ``default`` 并标记 ``changed=True``。"""
    text = as_str(value)
    options = tuple(allowed)
    if text in options:
        return text, False
    return default, True


def issue(level: str, code: str, message: str, *, field: str = "") -> dict:
    return {"level": level, "code": code, "message": message, "field": field}


def hard(code: str, message: str, *, field: str = "") -> dict:
    return issue("hard", code, message, field=field)


def soft(code: str, message: str, *, field: str = "") -> dict:
    return issue("soft", code, message, field=field)


def has_hard_issues(issues: Iterable[dict]) -> bool:
    return any(item.get("level") == "hard" for item in issues)


def normalize_quote(text: Any) -> str:
    """引语归一化：去除不可见字符、折叠所有空白、去首尾空白。"""
    if not isinstance(text, str):
        return ""
    cleaned = "".join(ch for ch in text if ch not in _INVISIBLE)
    cleaned = cleaned.replace("\xa0", " ")
    return _WS_RE.sub(" ", cleaned).strip()


def _normalized_with_map(text: str) -> tuple[str, list[int]]:
    """归一化文本，并记录归一化后每个字符在原文里的下标。"""
    chars: list[str] = []
    positions: list[int] = []
    pending_space = False
    for idx, ch in enumerate(text):
        if ch in _INVISIBLE:
            continue
        if ch.isspace() or ch == "\xa0":
            if chars:
                pending_space = True
            continue
        if pending_space:
            chars.append(" ")
            positions.append(idx)
            pending_space = False
        chars.append(ch)
        positions.append(idx)
    return "".join(chars), positions


def find_quote_span(full_text: Any, quote: Any) -> tuple[int, int] | None:
    """在 ``full_text`` 里定位逐字引语，返回原文区间 ``[start, end)``；找不到返回 None。

    先做原样 ``str.find``；失败再做空白折叠后的匹配，并把命中区间映射回原文下标
    （模型常把换行/全角空格改写成普通空格，这仍算逐字引语）。
    """
    if not isinstance(full_text, str) or not isinstance(quote, str):
        return None
    needle = quote.strip()
    if not needle or not full_text:
        return None
    direct = full_text.find(needle)
    if direct >= 0:
        return direct, direct + len(needle)
    norm_needle = normalize_quote(needle)
    if not norm_needle:
        return None
    norm_text, positions = _normalized_with_map(full_text)
    hit = norm_text.find(norm_needle)
    if hit < 0:
        return None
    start = positions[hit]
    end = positions[hit + len(norm_needle) - 1] + 1
    if end <= start:
        return None
    return start, end


def quote_is_verbatim(full_text: Any, quote: Any) -> bool:
    return find_quote_span(full_text, quote) is not None


def resolve_quote_span(
    full_text: str,
    quote: Any,
    *,
    start: Any = None,
    end: Any = None,
) -> tuple[str, tuple[int, int] | None, dict | None]:
    """文章轨用：校验/回填引语区间。

    规则：
    - 给了 ``start``/``end`` 且 ``full_text[start:end] == quote.strip()`` → 采用；
    - 给了区间但不一致 → 用 ``find_quote_span`` 重新定位；找到则改用新区间并记 soft；
    - 没给区间 → ``find_quote_span`` 定位首个命中并回填；找不到 → 记 hard；
    - 区间越界同样按「重新定位」处理，定位失败记 hard。

    返回 ``(清理后的引语文本, 区间或 None, issue 或 None)``。``quote`` 为空时返回
    ``("", None, None)``（调用方决定空引语是否合法）。
    """
    text = as_str(quote)
    if not text:
        return "", None, None
    s_int, e_int = as_int(start), as_int(end)
    if s_int is not None and e_int is not None:
        if 0 <= s_int < e_int <= len(full_text) and full_text[s_int:e_int] == text:
            return text, (s_int, e_int), None
        span = find_quote_span(full_text, text)
        if span is not None:
            return text, span, soft(
                "quote_span_reanchored",
                f"引语区间 [{s_int},{e_int}) 与正文不一致，已重新定位为 [{span[0]},{span[1]})",
                field="quote",
            )
        return text, None, hard(
            "quote_not_verbatim", "引语不是正文的逐字子串", field="quote"
        )
    span = find_quote_span(full_text, text)
    if span is None:
        return text, None, hard(
            "quote_not_verbatim", "引语不是正文的逐字子串", field="quote"
        )
    return text, span, soft(
        "quote_span_backfilled",
        f"未提供引语区间，已回填为 [{span[0]},{span[1]})",
        field="quote",
    )

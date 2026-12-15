"""媒体文件名生成的唯一实现。

以前三处各写一套：``handlers._download_output_name``（标题_内容ID）、
``handlers._download_bili_pages``（再拼 ``_01_分P标题``）、
``media_download._safe_name``（替换字符 + 截 100 字节）。结果是长标题 + 多P
叠加后总长度失控，或者分P标题被挤掉/内容 ID 被截掉导致同名覆盖。

规则只有一条：**最终文件名（含扩展名）的总 UTF-8 字节数不超过 150**，
后缀（内容 ID、分P编号、分P标题）优先保留，剩余预算才给标题。
"""

from __future__ import annotations

import re

#: Linux 单文件名单段上限 255 字节；给扩展名、``.video.m4s`` 临时文件等留余量。
MAX_FILENAME_BYTES = 150

_ILLEGAL_CHARS = re.compile(r'[/\\\x00\n\r\v\f:*?"<>|]')
_MULTI_UNDERSCORE = re.compile(r"_{2,}")


def truncate_bytes(text: str, limit: int) -> str:
    """按 UTF-8 字节截断且不截断多字节字符中间。"""
    if limit <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore")


def sanitize_component(value: object, *, fallback: str = "") -> str:
    """把任意文本化为安全的单个路径段（只清洗、不截断）。"""
    text = str(value or "")
    text = _ILLEGAL_CHARS.sub("_", text)
    text = text.replace(" ", "_")
    text = _MULTI_UNDERSCORE.sub("_", text)
    text = text.strip("._")
    return text or fallback


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8"))


def build_media_filename(
    title: object,
    *,
    cid: object = "",
    part: object = None,
    ext: str = "",
    part_title: object = "",
    max_bytes: int = MAX_FILENAME_BYTES,
) -> str:
    """生成 ``标题[_pN][_分P标题][_内容ID][ext]``，总字节数受 ``max_bytes`` 约束。

    后缀顺序固定：分P编号 → 分P标题 → 内容 ID。内容 ID 放最后，保证
    ``endswith(id)`` 检查始终成立（同内容不同视频绝不互相覆盖）。
    """
    normalized_ext = str(ext or "").strip().lower()
    if normalized_ext and not normalized_ext.startswith("."):
        normalized_ext = "." + normalized_ext
    ext_bytes = _byte_len(normalized_ext)
    # 预算针对整个文件名；扩展名本身若已超预算，至少还能留下一段主体。
    stem_budget = max(1, max_bytes - ext_bytes)

    clean_cid = sanitize_component(cid)
    clean_title = sanitize_component(title)
    part_suffix = f"_p{sanitize_component(part)}" if part not in (None, "") else ""
    cid_suffix = (
        f"_{clean_cid}" if clean_cid and clean_cid not in clean_title else ""
    )
    if not clean_title:
        # 没有标题就把内容 ID 当主名，不再重复追加后缀。
        clean_title = clean_cid or "video"
        cid_suffix = ""

    mandatory = part_suffix + cid_suffix
    mandatory_bytes = _byte_len(mandatory)
    if mandatory_bytes > stem_budget:
        # 内容 ID 本身异常长：截断内容 ID（而不是后面的主体），保证总长合规。
        overflow = mandatory_bytes - stem_budget
        if cid_suffix:
            cid_suffix = truncate_bytes(cid_suffix, max(0, _byte_len(cid_suffix) - overflow))
            mandatory = part_suffix + cid_suffix
            mandatory_bytes = _byte_len(mandatory)
    avail = max(0, stem_budget - mandatory_bytes)

    part_title_suffix = ""
    clean_part_title = sanitize_component(part_title)
    if clean_part_title:
        raw_part_title = f"_{clean_part_title}"
        # 分P标题最多占可用预算的 1/3，把大头留给主标题；短分P标题不受影响。
        pt_cap = max(0, avail // 3) if clean_title else avail
        part_title_suffix = truncate_bytes(raw_part_title, min(_byte_len(raw_part_title), pt_cap))
        avail -= _byte_len(part_title_suffix)

    head = truncate_bytes(clean_title, avail)
    if not head and cid_suffix:
        # 标题一个字节都放不下时，至少保留内容 ID 作为可读主体。
        head = truncate_bytes(clean_cid, max(1, _byte_len(cid_suffix) - 1))
    if not head:
        head = "video"
    name = head + part_suffix + part_title_suffix + cid_suffix + normalized_ext
    if _byte_len(name) > max_bytes:
        name = truncate_bytes(name, max(1, max_bytes - ext_bytes)) + normalized_ext
    return name


def strip_extension(name: str) -> str:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        return name
    return stem

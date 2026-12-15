"""Escaping helpers for generated service definitions (systemd / launchd)."""

from __future__ import annotations

import re
from xml.sax.saxutils import escape as _xml_escape

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def systemd_environment_line(key: str, value: object) -> str:
    """Render a safe ``Environment="KEY=value"`` line for a systemd unit.

    Unquoted ``Environment=KEY=value`` breaks on spaces/quotes and lets
    ``%`` be interpreted as a specifier (e.g. ``%h`` expands to a home
    directory, silently changing a password).  Inside double quotes systemd
    applies C-style escapes and still expands ``%`` specifiers, so ``%`` is
    doubled and backslashes/quotes/newlines are escaped.
    """
    if not _KEY_RE.match(key):
        raise ValueError(f"非法环境变量名：{key!r}")
    text = "" if value is None else str(value)
    out: list[str] = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "%":
            out.append("%%")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise ValueError(f"环境变量 {key} 含控制字符，拒绝写入 unit")
        else:
            out.append(ch)
    return f'Environment="{key}={"".join(out)}"'


def xml_text(value: object) -> str:
    """Escape a value for use as XML element text (launchd plist string)."""
    return _xml_escape("" if value is None else str(value), {'"': "&quot;", "'": "&apos;"})

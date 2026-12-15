"""Parse and write shell-compatible ``.env`` files without bash sourcing.

Why this exists
---------------
The installer used to write ``.env.local-install`` with an unquoted heredoc and
the runtime used to ``source`` it.  A password containing ``$`` or a path with
spaces either expanded at runtime or silently broke the file — and ``.env`` can
contain credentials.  This module parses the same shell-style quoting that
Compose/POSIX shells accept, and writes values back with safe quoting.

Atomic writes preserve the existing owner/mode (the updater sidecar runs as
root while ``.env`` belongs to the host user).  A single-file bind mount cannot
be replaced with ``rename`` (EBUSY, e.g. ZFS/Docker), so that case falls back
to an in-place write.  New files are created mode 0600 because they may carry
secrets.
"""

from __future__ import annotations

import errno
import os
import re
import tempfile
from pathlib import Path
from typing import Iterable, Mapping

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Values matching this need no quoting.  Deliberately excludes whitespace,
# quotes, ``$``, backticks, ``#``, ``&``, ``|``, ``;`` and newlines.
_SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:@%+,=-]+$")


class EnvFileError(ValueError):
    """Raised when an env file or assignment is malformed."""


def _decode_value(raw: str) -> str:
    """Decode the right-hand side of a ``KEY=value`` line.

    Supports single quotes, double quotes, backslash escapes and concatenation
    (``'a'"'"'b'`` — what :func:`shlex.quote` emits for values with apostrophes).
    Comments begin at an unquoted ``#`` that follows whitespace (or starts the
    value).  This mirrors what a POSIX shell and Docker Compose accept without
    executing anything.
    """
    out: list[str] = []
    i = 0
    n = len(raw)
    # Leading whitespace after '=' is not part of the value.
    while i < n and raw[i] in " \t":
        i += 1
    at_token_start = True
    while i < n:
        ch = raw[i]
        if ch in " \t":
            # Whitespace outside quotes separates; remember it only if more
            # value follows (some values deliberately contain spaces only when
            # quoted, so trailing whitespace is stripped).
            j = i
            while j < n and raw[j] in " \t":
                j += 1
            if j >= n or raw[j] == "#":
                break
            out.append(" ")
            i = j
            at_token_start = True
            continue
        if ch == "#" and at_token_start:
            break
        if ch == "'":
            i += 1
            start = i
            while i < n and raw[i] != "'":
                i += 1
            if i >= n:
                raise EnvFileError(f"未闭合的单引号：{raw!r}")
            out.append(raw[start:i])
            i += 1
            at_token_start = False
            continue
        if ch == '"':
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                c = raw[i]
                if c == '"':
                    i += 1
                    closed = True
                    break
                if c == "\\" and i + 1 < n:
                    nxt = raw[i + 1]
                    if nxt in ('"', "\\", "$", "`"):
                        buf.append(nxt)
                        i += 2
                        continue
                    if nxt == "n":
                        buf.append("\n")
                        i += 2
                        continue
                    if nxt == "t":
                        buf.append("\t")
                        i += 2
                        continue
                    if nxt == "r":
                        buf.append("\r")
                        i += 2
                        continue
                buf.append(c)
                i += 1
            if not closed:
                raise EnvFileError(f"未闭合的双引号：{raw!r}")
            out.append("".join(buf))
            at_token_start = False
            continue
        if ch == "\\" and i + 1 < n:
            out.append(raw[i + 1])
            i += 2
            at_token_start = False
            continue
        out.append(ch)
        i += 1
        at_token_start = False
    return "".join(out)


def parse_env_text(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        if "=" not in stripped:
            raise EnvFileError(f"第 {lineno} 行不是 KEY=VALUE：{line!r}")
        key, raw = stripped.split("=", 1)
        key = key.strip()
        if not _KEY_RE.match(key):
            raise EnvFileError(f"第 {lineno} 行键名非法：{key!r}")
        values[key] = _decode_value(raw)
    return values


def read_env(path: str | Path) -> dict[str, str]:
    p = Path(path)
    if not p.exists():
        return {}
    return parse_env_text(p.read_text(encoding="utf-8"))


def format_value(value: object) -> str:
    """Quote a value so both ``sh`` and Compose read it as one literal."""
    text = "" if value is None else str(value)
    if text and _SAFE_VALUE_RE.match(text):
        return text
    if any(ch in text for ch in "\n\r\t"):
        # A raw newline would terminate the assignment line for both our
        # line-based parser and most dotenv readers.  Compose accepts
        # backslash escapes inside double quotes, so use those for controls.
        escaped = (
            text.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    # POSIX single-quote escaping, understood by our parser and shells.
    return "'" + text.replace("'", "'\"'\"'") + "'"


def format_assignment(key: str, value: object) -> str:
    if not _KEY_RE.match(key):
        raise EnvFileError(f"非法环境变量名：{key!r}")
    return f"{key}={format_value(value)}"


def _line_key(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[len("export ") :].lstrip()
    if "=" not in stripped:
        return None
    key = stripped.split("=", 1)[0].strip()
    return key if _KEY_RE.match(key) else None


def upsert_lines(lines: Iterable[str], updates: Mapping[str, object]) -> list[str]:
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        key = _line_key(line)
        if key is not None and key in updates:
            if key in remaining:
                out.append(format_assignment(key, updates[key]))
                remaining.pop(key, None)
            # Drop duplicate assignments for keys we are rewriting.
            continue
        out.append(line)
    for key, value in updates.items():
        if key in remaining:
            out.append(format_assignment(key, value))
            remaining.pop(key, None)
    return out


def atomic_write_text(
    path: str | Path,
    content: str,
    *,
    mode_if_new: int = 0o600,
    encoding: str = "utf-8",
) -> None:
    """Atomically replace ``path``; fall back to in-place write on EBUSY.

    Preserves owner and mode of an existing file (the updater runs as root and
    must not turn a user-owned ``.env`` into ``root:600``).  Never leaves a
    temporary file behind.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        owned = p.stat()
        keep_owner: tuple[int, int] | None = (owned.st_uid, owned.st_gid)
        keep_mode: int | None = owned.st_mode & 0o777
    except FileNotFoundError:
        keep_owner = None
        keep_mode = None

    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if keep_owner is not None:
            try:
                os.chown(tmp, *keep_owner)
            except OSError:
                pass
        if keep_mode is not None:
            os.chmod(tmp, keep_mode)
        else:
            os.chmod(tmp, mode_if_new)
        try:
            os.replace(tmp, p)
            return
        except OSError as exc:
            if exc.errno != errno.EBUSY:
                raise
        # Single-file bind mount: cannot rename over it, truncate in place.
        with open(p, "w", encoding=encoding) as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def upsert_env(path: str | Path, updates: Mapping[str, object]) -> dict[str, str]:
    """Update/insert keys in ``path`` preserving unrelated lines and comments."""
    for key in updates:
        if not _KEY_RE.match(key):
            raise EnvFileError(f"非法环境变量名：{key!r}")
    p = Path(path)
    existing = p.read_text(encoding="utf-8") if p.exists() else ""
    lines = upsert_lines(existing.splitlines(), updates)
    content = "\n".join(lines)
    if content and not content.endswith("\n"):
        content += "\n"
    atomic_write_text(p, content)
    return read_env(p)


def write_env_file(
    path: str | Path,
    values: Mapping[str, object],
    *,
    header: str = "",
    mode_if_new: int = 0o600,
) -> None:
    """Write a complete env file (used by the installer).

    Idempotent: existing owner/mode are preserved.  Values are shell-quoted so
    passwords/database URLs cannot inject commands when the file is sourced.
    """
    lines: list[str] = []
    if header:
        for line in header.splitlines():
            lines.append(f"# {line}" if line and not line.startswith("#") else line)
    for key, value in values.items():
        lines.append(format_assignment(key, value))
    content = "\n".join(lines) + "\n"
    atomic_write_text(path, content, mode_if_new=mode_if_new)


def load_env_into_environ(path: str | Path, target: dict[str, str] | None = None) -> dict[str, str]:
    """Helper for ops scripts: parse a file and return an overlay dict."""
    data = read_env(path)
    if target is not None:
        target.update(data)
        return target
    return data

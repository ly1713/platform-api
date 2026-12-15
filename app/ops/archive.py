"""Safe backup archive creation, checksumming and extraction.

All tar handling in backup/restore/upgrade goes through this module so the
security checks cannot drift between the shell scripts and the updater sidecar:

* SHA-256 is computed with :mod:`hashlib` (``sha256sum`` does not exist on
  macOS).
* Every member is checked before extraction: absolute paths, ``..`` components
  and escaping links are rejected; device/FIFO members are never extracted.
* Extraction verifies the real destination path before writing so an in-archive
  symlink cannot redirect a later member outside the staging directory.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import posixpath
import re
import stat
import tarfile
import tempfile
from pathlib import Path
from typing import Iterable, Mapping

_CHUNK = 1024 * 1024
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


class ArchiveError(RuntimeError):
    """The archive is missing, corrupt or unsafe."""


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def checksum_path(package_path: str | Path) -> Path:
    return Path(str(package_path) + ".sha256")


def write_checksum(package_path: str | Path) -> str:
    """Write ``<sha256>  <basename>`` next to the package; return the digest."""
    from .envfile import atomic_write_text

    pkg = Path(package_path)
    digest = sha256_file(pkg)
    sidecar = checksum_path(pkg)
    atomic_write_text(sidecar, f"{digest}  {pkg.name}\n", mode_if_new=0o644)
    return digest


def verify_checksum(
    package_path: str | Path,
    *,
    required: bool = True,
    sidecar_path: str | Path | None = None,
) -> str:
    """Verify a package against its sidecar.

    Returns the verified digest (or ``""`` when the sidecar is absent and
    ``required=False``).  A present-but-wrong sidecar is always fatal.
    """
    pkg = Path(package_path)
    sidecar = Path(sidecar_path) if sidecar_path is not None else checksum_path(pkg)
    if not sidecar.exists():
        if required:
            raise ArchiveError(f"缺少校验文件 {sidecar.name}，拒绝使用来历不明的备份")
        return ""
    token = ""
    for line in sidecar.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            token = stripped.split()[0]
            break
    if not _HEX64.match(token):
        raise ArchiveError(f"校验文件格式非法：{sidecar.name}")
    actual = sha256_file(pkg)
    if not hmac.compare_digest(actual.lower(), token.lower()):
        raise ArchiveError(
            f"备份校验和不匹配（期望 {token[:12]}…，实际 {actual[:12]}…）：{pkg.name}"
        )
    return actual


def _normalize_member_name(name: str) -> str:
    # Backups created with ``tar -C dir .`` prefix entries with ``./``.
    normalized = name.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _unsafe_path(value: str) -> bool:
    if not value:
        return False
    if value.startswith("/"):
        return True
    if re.match(r"^[A-Za-z]:", value):
        return True
    parts = value.replace("\\", "/").split("/")
    return any(part == ".." for part in parts)


def normalize_member_name(name: str) -> str:
    """Public helper shared with restore package validation."""
    return _normalize_member_name(name)


def unsafe_member(member: tarfile.TarInfo) -> bool:
    """Whether a tar member could escape its extraction root."""
    if _unsafe_path(member.name):
        return True
    if member.issym() or member.islnk():
        linkname = str(member.linkname or "")
        if linkname.startswith("/") or re.match(r"^[A-Za-z]:", linkname):
            return True
        normalized_link = linkname.replace("\\", "/")
        if member.issym():
            # A relative symlink is fine as long as resolving it from the
            # member's directory stays inside the extraction root.
            base = posixpath.dirname(_normalize_member_name(member.name))
            resolved = posixpath.normpath(posixpath.join(base, normalized_link))
            if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
                return True
        else:
            # Hard-link targets are interpreted relative to the archive root.
            if _unsafe_path(linkname):
                return True
            resolved = posixpath.normpath(_normalize_member_name(normalized_link))
            if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
                return True
    if member.ischr() or member.isblk() or member.isfifo():
        return True
    return False


def _iter_validated(tar_path: str | Path, *, allow_links: bool):
    try:
        with tarfile.open(tar_path, "r:gz") as tar:
            for member in tar:
                if unsafe_member(member):
                    raise ArchiveError(f"压缩包含越界路径：{member.name!r}")
                if (member.issym() or member.islnk()) and not allow_links:
                    raise ArchiveError(f"压缩包含不支持的链接成员：{member.name!r}")
                yield member
    except ArchiveError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise ArchiveError(f"无法读取压缩包 {Path(tar_path).name}：{exc}") from exc


def validate_tar(tar_path: str | Path, *, allow_links: bool = False) -> list[str]:
    """Validate every member; return normalized names of regular files."""
    names: list[str] = []
    for member in _iter_validated(tar_path, allow_links=allow_links):
        normalized = _normalize_member_name(member.name)
        if member.isfile():
            names.append(normalized)
    return names


def validate_nested_tar(tar_path: str | Path) -> int:
    """Validate ``data.tar.gz`` without extracting; require usable content."""
    regular = 0
    for member in _iter_validated(tar_path, allow_links=True):
        if member.isfile():
            regular += 1
    if regular == 0:
        raise ArchiveError("data.tar.gz 没有可用文件，拒绝恢复")
    return regular


def extract_package_files(
    package_path: str | Path,
    dest_dir: str | Path,
    allowed_names: Iterable[str],
) -> dict[str, Path]:
    """Extract only the known top-level payload files from a backup package.

    Unknown extra members are ignored, but every member is still checked for
    path traversal before anything is read.  Returns ``{name: path}`` for the
    names actually present.
    """
    allowed = set(allowed_names)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    found: dict[str, Path] = {}
    seen: set[str] = set()
    try:
        with tarfile.open(package_path, "r:gz") as tar:
            members = list(tar)
            for member in members:
                if unsafe_member(member):
                    raise ArchiveError(f"备份包含越界路径：{member.name!r}")
                if member.issym() or member.islnk():
                    raise ArchiveError(f"备份包含不支持的链接成员：{member.name!r}")
            for member in members:
                normalized = _normalize_member_name(member.name)
                if not normalized or normalized in (".",):
                    continue
                if normalized not in allowed:
                    continue
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ArchiveError(f"备份成员类型非法：{member.name!r}")
                if normalized in seen:
                    raise ArchiveError(f"备份包含重复成员：{normalized}")
                seen.add(normalized)
                source = tar.extractfile(member)
                if source is None:
                    raise ArchiveError(f"无法读取备份成员：{normalized}")
                target = dest / normalized
                with open(target, "wb") as out:
                    while chunk := source.read(_CHUNK):
                        out.write(chunk)
                found[normalized] = target
    except ArchiveError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise ArchiveError(f"读取备份失败：{exc}") from exc
    return found


def safe_extract_tar(tar_path: str | Path, dest_dir: str | Path, *, mode: str = "r:gz") -> None:
    """Extract a tar.gz into ``dest_dir`` after full member validation.

    Preserves regular files, directories and safe intra-root symlinks; refuses
    links escaping the root and non-regular special files.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dest_real = os.path.realpath(dest)
    try:
        tar = tarfile.open(tar_path, mode)
    except (OSError, tarfile.TarError) as exc:
        raise ArchiveError(f"无法读取压缩包 {Path(tar_path).name}：{exc}") from exc
    with tar:
        members = list(tar)
        for member in members:
            if unsafe_member(member):
                raise ArchiveError(f"压缩包含越界路径：{member.name!r}")
        for member in members:
            normalized = _normalize_member_name(member.name)
            if not normalized or normalized in (".",):
                continue
            target = dest / normalized
            parent = target.parent
            parent.mkdir(parents=True, exist_ok=True)
            parent_real = os.path.realpath(parent)
            if parent_real != dest_real and not parent_real.startswith(dest_real + os.sep):
                raise ArchiveError(f"解压目标越界：{member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if member.issym():
                linkname = str(member.linkname or "")
                resolved = os.path.realpath(os.path.join(parent_real, linkname))
                if resolved != dest_real and not resolved.startswith(dest_real + os.sep):
                    raise ArchiveError(f"符号链接越界：{member.name!r}")
                if os.path.lexists(target):
                    if os.path.isdir(target) and not os.path.islink(target):
                        raise ArchiveError(f"解压目标与目录冲突：{member.name!r}")
                    os.unlink(target)
                os.symlink(linkname, target)
                continue
            if member.islnk():
                linkname = _normalize_member_name(str(member.linkname or ""))
                source = dest / linkname
                if not source.exists() or os.path.islink(source):
                    raise ArchiveError(f"硬链接目标不存在或非法：{member.name!r}")
                source_real = os.path.realpath(source)
                if source_real != dest_real and not source_real.startswith(dest_real + os.sep):
                    raise ArchiveError(f"硬链接越界：{member.name!r}")
                if os.path.lexists(target):
                    os.unlink(target)
                os.link(source, target)
                continue
            if not member.isfile():
                raise ArchiveError(f"不支持的压缩包成员类型：{member.name!r}")
            if os.path.islink(target):
                raise ArchiveError(f"解压目标是指向别处的符号链接：{member.name!r}")
            source = tar.extractfile(member)
            if source is None:
                raise ArchiveError(f"无法读取压缩包成员：{member.name!r}")
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(target, flags, 0o600)
            try:
                with os.fdopen(fd, "wb") as out:
                    while chunk := source.read(_CHUNK):
                        out.write(chunk)
                mode = member.mode & 0o777 & ~0o6000  # never preserve suid/sgid
                if mode:
                    os.chmod(target, mode)
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise


def write_manifest(work_dir: str | Path, manifest: Mapping, payload_names: Iterable[str]) -> dict:
    """Write ``manifest.json`` including checksums and member list."""
    work = Path(work_dir)
    names = list(payload_names)
    checksums = {name: sha256_file(work / name) for name in names}
    data = dict(manifest)
    data["includes"] = names
    data["checksums"] = checksums
    data["members"] = ["manifest.json", *names]
    (work / "manifest.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return data


def create_package(
    work_dir: str | Path,
    package_path: str | Path,
    manifest: Mapping,
    payload_names: Iterable[str],
    *,
    write_sidecar: bool = True,
) -> dict:
    """Build a backup ``.tar.gz`` from ``work_dir`` and write its ``.sha256``.

    The package is written to a temporary name and renamed into place only
    after the tar stream closes, so a crash cannot leave a truncated backup
    that looks complete.
    """
    work = Path(work_dir)
    pkg = Path(package_path)
    pkg.parent.mkdir(parents=True, exist_ok=True)
    names = list(payload_names)
    data = write_manifest(work, manifest, names)
    ordered = ["manifest.json", *names]
    fd, tmp = tempfile.mkstemp(dir=str(pkg.parent), prefix=f".{pkg.name}.", suffix=".tmp")
    os.close(fd)
    try:
        with tarfile.open(tmp, "w:gz") as tar:
            for name in ordered:
                tar.add(work / name, arcname=name, recursive=False)
        os.replace(tmp, pkg)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    if write_sidecar:
        write_checksum(pkg)
    return data


def read_manifest(work_dir: str | Path) -> dict:
    path = Path(work_dir) / "manifest.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ArchiveError(f"manifest.json 无效：{exc}") from exc


def make_data_tar(
    source_dir: str | Path,
    dest_tar: str | Path,
    *,
    exclude_basenames: set[str] | None = None,
) -> int:
    """Archive a directory tree for backup, skipping live DB/WAL/pid files.

    SQLite's authoritative snapshot is stored separately (online backup API),
    and copying ``-wal``/``-shm`` alongside a different DB file makes the
    restored DB corrupt.  Pid files of stopped processes are stale too.
    """
    source = Path(source_dir)
    if not source.is_dir():
        raise ArchiveError(f"数据目录不存在：{source}")
    excluded = exclude_basenames or {
        "platform.db",
        "platform.db-wal",
        "platform.db-shm",
        "server.pid",
        "worker.pid",
    }
    count = 0
    dest = Path(dest_tar)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tar:
        for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
            rel_dir = os.path.relpath(dirpath, source)
            if rel_dir == ".":
                rel_dir = ""
            # Hide our own staging leftovers if a previous operation was killed.
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in {".restore-stage", ".restore-old"}
            )
            for filename in sorted(filenames):
                if filename in excluded:
                    continue
                full = os.path.join(dirpath, filename)
                rel = os.path.join(rel_dir, filename) if rel_dir else filename
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if stat.S_ISSOCK(st.st_mode) or stat.S_ISFIFO(st.st_mode):
                    continue
                tar.add(full, arcname=rel, recursive=False)
                count += 1
            for directory in dirnames:
                full = os.path.join(dirpath, directory)
                rel = os.path.join(rel_dir, directory) if rel_dir else directory
                if os.path.islink(full):
                    # Archive symlinks as links; safe_extract enforces containment.
                    tar.add(full, arcname=rel, recursive=False)
    return count

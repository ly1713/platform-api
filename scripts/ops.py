#!/usr/bin/env python3
"""Operational CLI used by the shell entrypoints in ``scripts/``.

All backup / restore / upgrade / service / health logic lives in
:mod:`app.ops` (standard library only), so this wrapper works both with the
project virtualenv and with the system ``python3`` during an upgrade.  The
shell scripts keep their CLI and output conventions while delegating here.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ops import archive, backup, compose, doctor, envfile, health, release, restore, units  # noqa: E402
from app.ops.services import LocalServices  # noqa: E402


def _err(message: str) -> None:
    print(f"!! {message}", file=sys.stderr)


def _print_checksum(package: str) -> None:
    print(f"==> 校验：{archive.checksum_path(package)}")


def _cmd_backup_docker(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    backup_dir = os.environ.get("BACKUP_DIR") or str(root / "backups")
    result = backup.backup_docker(
        root,
        backup_dir=backup_dir,
        version=os.environ.get("PLATFORM_VERSION") or None,
        data_volume=os.environ.get("DATA_VOLUME") or None,
    )
    print(f"==> 备份版本 {result['version']} → {backup_dir}")
    print(f"==> 完成：{result['package']}")
    _print_checksum(result["package"])
    return 0


def _cmd_backup_local(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    backup_dir = os.environ.get("BACKUP_DIR") or str(root / "backups")
    env_file = os.environ.get("PLATFORM_LOCAL_ENV_FILE") or None
    result = backup.backup_local(
        root,
        env_file=env_file,
        backup_dir=backup_dir,
        version=os.environ.get("PLATFORM_VERSION") or None,
    )
    print(f"==> 备份版本 {result['version']} → {backup_dir}")
    print(f"==> 完成：{result['package']}")
    _print_checksum(result["package"])
    return 0


def _cmd_restore_docker(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    pkg = args.package
    if not Path(pkg).is_file():
        _err(f"备份包不存在：{pkg}")
        return 2
    print("==> 校验备份完整性")
    print("==> [1/4] 停止 api/worker（保留 db）")
    print("==> [2/4] 还原数据库（--clean 覆盖）")
    print("==> [3/4] 还原 /data 卷")
    print("==> [4/4] 重启")
    result = restore.restore_docker(
        root,
        pkg,
        expected_version="",
        wait_timeout=float(os.environ.get("WAIT_TIMEOUT", "90")),
    )
    port = compose.compose_host_port(compose_file=None, cwd=root)
    print(
        f"==> 完成。校验：curl -s http://127.0.0.1:{port or '9100'}/api/system/version"
    )
    print(json.dumps(result.get("health", {}), ensure_ascii=False))
    return 0


def _cmd_restore_local(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    pkg = args.package
    if not Path(pkg).is_file():
        _err(f"备份包不存在：{pkg}")
        return 2
    env_file = os.environ.get("PLATFORM_LOCAL_ENV_FILE") or None
    backup_dir = os.environ.get("BACKUP_DIR") or None
    print("==> [1/4] 停止 API 与 worker")
    print("==> [2/4] 恢复数据库")
    print("==> [3/4] 恢复数据目录（原子替换）")
    print("==> [4/4] 启动 API 与 worker")
    result = restore.restore_local(
        root,
        pkg,
        env_file=env_file,
        backup_dir=backup_dir,
        expected_version="",
        wait_timeout=float(os.environ.get("WAIT_TIMEOUT", "90")),
    )
    print(json.dumps(result.get("health", {}), ensure_ascii=False))
    return 0


def _cmd_upgrade_docker(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    result = release.upgrade_docker(
        root,
        args.target,
        expected_commit=args.expected_commit or "",
        wait_timeout=float(os.environ.get("WAIT_TIMEOUT", "90")),
    )
    print("==> 服务已就绪：")
    print(json.dumps(result.get("health", {}), ensure_ascii=False))
    return 0


def _cmd_upgrade_local(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    result = release.upgrade_local(
        root,
        args.target,
        env_file=os.environ.get("PLATFORM_LOCAL_ENV_FILE") or None,
        expected_commit=args.expected_commit or "",
        skip_web_build=os.environ.get("SKIP_WEB_BUILD") == "1",
        wait_timeout=float(os.environ.get("WAIT_TIMEOUT", "90")),
    )
    print("==> 服务已就绪：")
    print(json.dumps(result.get("health", {}), ensure_ascii=False))
    return 0


def _cmd_compose_volume(args: argparse.Namespace) -> int:
    value = compose.compose_volume_name(args.logical, cwd=Path(args.root).resolve())
    print(value)
    return 0 if value else 1


def _cmd_compose_port(args: argparse.Namespace) -> int:
    print(compose.compose_host_port(cwd=Path(args.root).resolve()))
    return 0


def _cmd_compose_service_env(args: argparse.Namespace) -> int:
    print(
        compose.compose_service_env(
            args.service,
            args.key,
            args.fallback,
            cwd=Path(args.root).resolve(),
        )
    )
    return 0


def _cmd_compose_app_version(args: argparse.Namespace) -> int:
    print(compose.compose_app_version(cwd=Path(args.root).resolve()))
    return 0


def _cmd_updater_image_available(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    image = compose.resolve_updater_image(args.version, cwd=root)
    if image and compose.updater_image_available(args.version, cwd=root):
        print(image)
        return 0
    return 1


def _cmd_wait_healthy(args: argparse.Namespace) -> int:
    result = health.wait_healthy(
        args.base_url,
        args.expected_version or "",
        expected_commit=args.expected_commit or "",
        timeout=args.timeout,
        interval=args.interval,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _local_services(args: argparse.Namespace) -> LocalServices:
    return LocalServices(
        Path(args.root).resolve(),
        env_file=(Path(args.env_file) if args.env_file else None),
    )


def _cmd_local_stop(args: argparse.Namespace) -> int:
    _local_services(args).stop()
    return 0


def _cmd_local_start(args: argparse.Namespace) -> int:
    _local_services(args).start()
    return 0


def _cmd_local_status(args: argparse.Namespace) -> int:
    print(json.dumps(_local_services(args).status(), ensure_ascii=False))
    return 0


def _cmd_local_kind(args: argparse.Namespace) -> int:
    print(_local_services(args).kind())
    return 0


def _cmd_local_wait_healthy(args: argparse.Namespace) -> int:
    svc = _local_services(args)
    result = svc.wait_healthy(
        args.expected_version or "",
        expected_commit=args.expected_commit or "",
        timeout=args.timeout,
        interval=args.interval,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_write_local_env(args: argparse.Namespace) -> int:
    path = Path(args.path)
    header = (
        "由 scripts/install-local.sh 生成（无 Docker 安装）。可手工调整后重启。\n"
        "值按 shell 规则转义，可安全被 sh/Compose 读取；文件权限默认 600。"
    )
    values = {
        "PLATFORM_HOST": os.environ.get("PLATFORM_WRITE_HOST", "127.0.0.1"),
        "PLATFORM_PORT": os.environ.get("PLATFORM_WRITE_PORT", "9100"),
        "PLATFORM_DATABASE_URL": os.environ.get("PLATFORM_WRITE_DATABASE_URL", ""),
        "PLATFORM_SERVE_FRONTEND": os.environ.get("PLATFORM_WRITE_SERVE_FRONTEND", "true"),
        "PLATFORM_DATA_DIR": os.environ.get("PLATFORM_WRITE_DATA_DIR", ""),
        "PLATFORM_CREDENTIAL_KEY_FILE": os.environ.get(
            "PLATFORM_WRITE_CREDENTIAL_KEY_FILE", ""
        ),
        "PLATFORM_AUTO_CREATE_TABLES": "false",
        "PLATFORM_RUN_MIGRATIONS": "true",
    }
    envfile.write_env_file(path, values, header=header, mode_if_new=0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    result = doctor.run_doctor(
        Path(args.root).resolve(),
        mode=args.mode or None,
        env_file=args.env_file or None,
        compose_file=args.compose_file or None,
    )
    for check in result["checks"]:
        tag = {"ok": "OK", "warn": "WARN", "error": "ERROR"}.get(
            check["level"], check["level"].upper()
        )
        print(f"[{tag}] {check['name']}: {check['detail']}")
    return 0 if result["ok"] else 1


def _cmd_systemd_env(args: argparse.Namespace) -> int:
    print(units.systemd_environment_line(args.key, args.value))
    return 0


def _cmd_xml_escape(args: argparse.Namespace) -> int:
    print(units.xml_text(args.value))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="platform-api 运维命令")
    parser.add_argument("--root", default=str(ROOT), help="部署根目录")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_root(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--root", dest="sub_root", default=None)
        return p

    p = sub.add_parser("backup-docker")
    add_root(p)
    p.set_defaults(func=_cmd_backup_docker)

    p = sub.add_parser("backup-local")
    add_root(p)
    p.set_defaults(func=_cmd_backup_local)

    p = sub.add_parser("restore-docker")
    add_root(p)
    p.add_argument("package")
    p.set_defaults(func=_cmd_restore_docker)

    p = sub.add_parser("restore-local")
    add_root(p)
    p.add_argument("package")
    p.set_defaults(func=_cmd_restore_local)

    p = sub.add_parser("upgrade-docker")
    add_root(p)
    p.add_argument("target")
    p.add_argument("--expected-commit", default="")
    p.set_defaults(func=_cmd_upgrade_docker)

    p = sub.add_parser("upgrade-local")
    add_root(p)
    p.add_argument("target")
    p.add_argument("--expected-commit", default="")
    p.set_defaults(func=_cmd_upgrade_local)

    p = sub.add_parser("compose-volume")
    add_root(p)
    p.add_argument("logical")
    p.set_defaults(func=_cmd_compose_volume)

    p = sub.add_parser("compose-port")
    add_root(p)
    p.set_defaults(func=_cmd_compose_port)

    p = sub.add_parser("compose-service-env")
    add_root(p)
    p.add_argument("service")
    p.add_argument("key")
    p.add_argument("fallback", nargs="?", default="")
    p.set_defaults(func=_cmd_compose_service_env)

    p = sub.add_parser("compose-app-version")
    add_root(p)
    p.set_defaults(func=_cmd_compose_app_version)

    p = sub.add_parser("updater-image-available")
    add_root(p)
    p.add_argument("version")
    p.set_defaults(func=_cmd_updater_image_available)

    p = sub.add_parser("wait-healthy")
    p.add_argument("--base-url", required=True)
    p.add_argument("--expected-version", default="")
    p.add_argument("--expected-commit", default="")
    p.add_argument("--timeout", type=float, default=90.0)
    p.add_argument("--interval", type=float, default=2.0)
    p.set_defaults(func=_cmd_wait_healthy)

    for name, func in (
        ("local-stop", _cmd_local_stop),
        ("local-start", _cmd_local_start),
        ("local-status", _cmd_local_status),
        ("local-kind", _cmd_local_kind),
    ):
        p = sub.add_parser(name)
        add_root(p)
        p.add_argument("--env-file", default=None)
        p.set_defaults(func=func)

    p = sub.add_parser("local-wait-healthy")
    add_root(p)
    p.add_argument("--env-file", default=None)
    p.add_argument("--expected-version", default="")
    p.add_argument("--expected-commit", default="")
    p.add_argument("--timeout", type=float, default=90.0)
    p.add_argument("--interval", type=float, default=2.0)
    p.set_defaults(func=_cmd_local_wait_healthy)

    p = sub.add_parser("write-local-env")
    p.add_argument("--path", required=True)
    p.set_defaults(func=_cmd_write_local_env)

    p = sub.add_parser("doctor")
    add_root(p)
    p.add_argument("--mode", default=None)
    p.add_argument("--env-file", default=None)
    p.add_argument("--compose-file", default=None)
    p.set_defaults(func=_cmd_doctor)

    p = sub.add_parser("systemd-env")
    p.add_argument("key")
    p.add_argument("value")
    p.set_defaults(func=_cmd_systemd_env)

    p = sub.add_parser("xml-escape")
    p.add_argument("value")
    p.set_defaults(func=_cmd_xml_escape)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Subcommands accept their own --root after the command name; prefer it.
    sub_root = getattr(args, "sub_root", None)
    if sub_root:
        args.root = sub_root
    try:
        return int(args.func(args) or 0)
    except (
        backup.BackupError,
        restore.RestoreError,
        archive.ArchiveError,
        envfile.EnvFileError,
        health.HealthError,
        release.ReleaseError,
        ValueError,
        OSError,
    ) as exc:
        _err(str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001 - ServiceError etc. without import cycle
        _err(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

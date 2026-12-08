#!/usr/bin/env python3
"""把目标版本 pin 回 compose 同目录的 .env（命令行升级路径用）。

为什么需要它：``scripts/upgrade.sh` 一直用 ``PLATFORM_VERSION=$TARGET docker
compose up -d`` 的**临时环境变量**升级，从不写盘。于是升级"成功"后 .env 仍停在
旧版本，之后任何一次裸 ``docker compose up -d``（宿主机重启、手工排障、watchdog
拉起）都会按 .env 重建，**静默降级回会 OOM 的旧版**。网页一键升级早就会 pin
（``app/updater/versionstate.py``），命令行路径一直漏着——2026-12-08 在 NAS 上
踩到（v1.0.27 跑了 v1.0.28）。

直接用 runtime 的 ``write_pinned_version``，不另写一份写盘逻辑：属主/权限保留、
原子替换、EBUSY 单文件挂载兜底这些都只该有一处实现。

用法：
    python3 scripts/pin_env_version.py /path/.env --pin-version v1.0.30 [--pin-updater]

``--pin-updater`` 只在目标版本确有配套边车镜像时由 upgrade.sh 传入；没有时**不写**
``PLATFORM_UPDATER_VERSION``，避免把边车钉到不存在的 tag 上。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 允许从仓库根直接运行（升级脚本在 checkout 根执行）。
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.updater.versionstate import write_pinned_version  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把版本号原子写回 .env")
    ap.add_argument("env_file", help=".env 路径")
    ap.add_argument("--pin-version", required=True, help="要写入的 PLATFORM_VERSION")
    ap.add_argument(
        "--pin-updater",
        action="store_true",
        help="同时把 PLATFORM_UPDATER_VERSION 写成同一版本（仅当边车镜像确实存在）",
    )
    args = ap.parse_args(argv)

    version = args.pin_version
    try:
        write_pinned_version(
            args.env_file,
            version,
            updater_version=version if args.pin_updater else None,
        )
    except ValueError as exc:
        print(f"!! {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"!! 写入 {args.env_file} 失败：{exc}", file=sys.stderr)
        return 1
    print(f"   已 pin PLATFORM_VERSION={version}" + (" 与 PLATFORM_UPDATER_VERSION" if args.pin_updater else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

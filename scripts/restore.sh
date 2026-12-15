#!/usr/bin/env bash
# 从备份还原（契约 I4）：校验 → 停服务 → 恢复 DB 与 /data → 启动 → 版本+DB 健康检查。
#
# 用法：./scripts/restore.sh backups/backup-v1.2.0-20261011T....tar.gz
#
# 实现统一在 app/ops/restore.py（scripts/ops.py restore-docker）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PKG="${1:-}"
[ -n "$PKG" ] && [ -f "$PKG" ] || { echo "用法: $0 <backup-*.tar.gz>" >&2; exit 1; }
exec python3 "$ROOT/scripts/ops.py" restore-docker --root "$ROOT" "$PKG"

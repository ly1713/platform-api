#!/usr/bin/env bash
# 升级前强制备份（契约 I4）：数据库 + /data 卷（含 secret.key）+ 版本信息。
#
# 用法：
#   ./scripts/backup.sh                     # Docker Compose 部署
#   BACKUP_DIR=/path ./scripts/backup.sh    # 指定输出目录
#
# 实现统一在 app/ops/backup.py（scripts/ops.py backup-docker）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
exec python3 "$ROOT/scripts/ops.py" backup-docker --root "$ROOT"

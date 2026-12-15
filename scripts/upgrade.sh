#!/usr/bin/env bash
# 升级编排（契约 I4 前置：先备份，失败即中止）。
#
# 用法：
#   ./scripts/upgrade.sh v1.3.0          # Docker Compose 部署
#   MODE=local ./scripts/upgrade.sh v1.3.0
#
# 状态机统一在 app/ops/release.py：prepare → backup → stop → deploy+migrate →
# start+verify → commit（只有健康检查与 db_in_sync 通过后才 pin 版本）。
# 不执行 Alembic downgrade；失败时自动回滚到备份并重新拉起旧服务。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

TARGET="${1:-}"
[ -n "$TARGET" ] || { echo "用法: $0 <目标版本如 v1.3.0>" >&2; exit 1; }

echo "==> 升级目标：${TARGET}（当前 $(git describe --tags --always 2>/dev/null || echo unknown)）"

MODE="${MODE:-docker}"
if [ "$MODE" = "local" ]; then
  exec python3 "$ROOT/scripts/ops.py" upgrade-local --root "$ROOT" "$TARGET"
fi
exec python3 "$ROOT/scripts/ops.py" upgrade-docker --root "$ROOT" "$TARGET"

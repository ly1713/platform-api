#!/usr/bin/env bash
# Restore a no-Docker source install from scripts/backup-local.sh.
#
# Usage: ./scripts/restore-local.sh backups/backup-<version>-<timestamp>.tar.gz
#
# Everything that can be validated (env file, checksum, manifest, data.tar.gz,
# DB integrity, engine compatibility) is checked before services are stopped.
# Implementation lives in app/ops/restore.py.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PKG="${1:-}"
[ -n "$PKG" ] && [ -f "$PKG" ] || { echo "用法: $0 <backup-*.tar.gz>" >&2; exit 1; }
exec python3 "$ROOT/scripts/ops.py" restore-local --root "$ROOT" "$PKG"

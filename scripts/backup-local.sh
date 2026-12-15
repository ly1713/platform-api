#!/usr/bin/env bash
# Local (no-Docker) backup for source installs.
#
# SQLite uses an online snapshot (safe while the DB is live); PostgreSQL uses
# pg_dump.  Implementation lives in app/ops/backup.py.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
exec python3 "$ROOT/scripts/ops.py" backup-local --root "$ROOT"

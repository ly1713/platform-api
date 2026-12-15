#!/usr/bin/env bash
# Shared Compose deployment helpers for operational scripts.
#
# All parsing/quoting lives in app/ops/compose.py; these functions only keep the
# historical shell function names and output contract.

_compose_ops_script() {
  local root="${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
  printf '%s/scripts/ops.py' "$root"
}

_compose_ops_root() {
  printf '%s' "${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
}

compose_volume_name() {
  local logical="$1"
  python3 "$(_compose_ops_script)" compose-volume --root "$(_compose_ops_root)" "$logical" 2>/dev/null || true
}

compose_host_port() {
  local port
  port="$(python3 "$(_compose_ops_script)" compose-port --root "$(_compose_ops_root)" 2>/dev/null || true)"
  printf '%s' "${port:-9100}"
}

compose_service_env() {
  local service="$1"
  local key="$2"
  local fallback="${3:-}"
  local value
  value="$(python3 "$(_compose_ops_script)" compose-service-env --root "$(_compose_ops_root)" "$service" "$key" "$fallback" 2>/dev/null || true)"
  printf '%s' "${value:-$fallback}"
}

compose_app_version() {
  python3 "$(_compose_ops_script)" compose-app-version --root "$(_compose_ops_root)" 2>/dev/null || true
}

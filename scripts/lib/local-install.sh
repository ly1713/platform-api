#!/usr/bin/env bash
# Shared runtime controls for no-Docker source installs.
#
# The actual process/service logic (systemd, launchd, pidfile, port checks,
# health) lives in app/ops/services.py; these functions are thin compatibility
# wrappers that keep the old function names for scripts and operators.

local_env_file() {
  printf '%s' "${PLATFORM_LOCAL_ENV_FILE:-$ROOT/.env.local-install}"
}

_local_ops_script() {
  printf '%s/scripts/ops.py' "${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
}

_local_ops_root() {
  printf '%s' "${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
}

local_service_kind() {
  python3 "$(_local_ops_script)" local-kind --root "$(_local_ops_root)" --env-file "$(local_env_file)"
}

local_stop_services() {
  python3 "$(_local_ops_script)" local-stop --root "$(_local_ops_root)" --env-file "$(local_env_file)"
}

local_start_services() {
  python3 "$(_local_ops_script)" local-start --root "$(_local_ops_root)" --env-file "$(local_env_file)"
}

local_stop() {
  local_stop_services
}

local_start() {
  local_start_services
}

local_load_env() {
  local file
  file="$(local_env_file)"
  if [ -f "$file" ]; then
    # Export safely quoted assignments without executing user-edited text.
    local exports
    exports="$(python3 - "$(_local_ops_root)" "$file" <<'PY'
import shlex, sys
root, path = sys.argv[1], sys.argv[2]
sys.path.insert(0, root)
from app.ops.envfile import read_env
for key, value in read_env(path).items():
    print(f"export {key}={shlex.quote(value)}")
PY
)"
    eval "$exports"
  fi
  : "${PLATFORM_DATA_DIR:=$(_local_ops_root)/data}"
  : "${PLATFORM_PORT:=9100}"
  : "${PLATFORM_HOST:=127.0.0.1}"
}

local_data_dir() {
  python3 - "$(_local_ops_root)" "$(local_env_file)" "${PLATFORM_DATA_DIR:-}" <<'PY'
import sys
root, path, fallback = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, root)
from app.ops.envfile import read_env
try:
    values = read_env(path)
except Exception:
    values = {}
print(values.get("PLATFORM_DATA_DIR") or fallback or (root + "/data"))
PY
}

local_port_in_use() {
  python3 - "$1" "$2" <<'PY'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    sock.settimeout(0.4)
    raise SystemExit(0 if sock.connect_ex((probe_host, port)) == 0 else 1)
PY
}

#!/bin/bash
# Foreground edge gateway; never changes firewall/router or provisions credentials.
set -euo pipefail
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
source "$PROJECT_ROOT/scripts/_workspace_paths.sh"
source "$PROJECT_ROOT/scripts/_security_preflight.sh"
security_preflight
SECURITY_PYTHON="$(get_shared_sglang_python "$PROJECT_ROOT")"
NGINX_COMMAND="${NGINX_BINARY:-nginx}"
command -v "$NGINX_COMMAND" >/dev/null || { echo "Install/provide Nginx before starting the gateway." >&2; exit 1; }
GATEWAY_RUNTIME_DIR="${GATEWAY_RUNTIME_DIR:-$PROJECT_ROOT/data/security/nginx}"
mkdir -p "$GATEWAY_RUNTIME_DIR"
chmod 700 "$GATEWAY_RUNTIME_DIR"
GATEWAY_RUNTIME_DIR="$(cd "$GATEWAY_RUNTIME_DIR" && pwd)"
GATEWAY_CONFIG="$GATEWAY_RUNTIME_DIR/nginx.conf"
"$SECURITY_PYTHON" "$PROJECT_ROOT/scripts/security_admin.py" --overall "$LLM_OVERALL_CONFIG" render-nginx --output "$GATEWAY_CONFIG"
"$NGINX_COMMAND" -t -p "$GATEWAY_RUNTIME_DIR/" -c "$GATEWAY_CONFIG"
exec "$NGINX_COMMAND" -p "$GATEWAY_RUNTIME_DIR/" -c "$GATEWAY_CONFIG" -g 'daemon off;'

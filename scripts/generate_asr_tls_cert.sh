#!/bin/bash
# Compatibility command only: shared security.tls owns all TLS materials.
set -euo pipefail
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
source "$PROJECT_ROOT/scripts/_workspace_paths.sh"
SECURITY_PYTHON="$(get_shared_sglang_python "$PROJECT_ROOT")"
if [ "${1:-}" = "--force" ]; then
    echo "--force previously rotated CA trust and is no longer accepted. Use explicit init-ca, issue-server, renew-server or rotate-ca." >&2
    exit 2
fi
if [ $# -eq 0 ]; then
    echo "TLS moved to security.tls. Pass init-ca, issue-server, renew-server or rotate-ca explicitly." >&2
    exit 2
fi
exec "$SECURITY_PYTHON" "$PROJECT_ROOT/scripts/security_admin.py" "$@"

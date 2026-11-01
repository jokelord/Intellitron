#!/bin/bash
# Private Next upstream; gateway owns HTTPS and browser-visible addresses.
set -euo pipefail
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
source "$PROJECT_ROOT/scripts/_workspace_paths.sh"
source "$PROJECT_ROOT/scripts/_security_preflight.sh"
security_preflight frontend
FRONTEND_PYTHON="$(get_shared_sglang_python "$PROJECT_ROOT")"
cd "$PROJECT_ROOT"
eval "$("$FRONTEND_PYTHON" - "$PROJECT_ROOT" "$LLM_OVERALL_CONFIG" <<'PYCONFIG'
import os
import sys
from pathlib import Path
from backend.security.deployment import frontend_settings
root, overall = Path(sys.argv[1]), Path(sys.argv[2])
effective = frontend_settings(overall_path=overall, project_root=root, environ=os.environ)
print(f"FRONTEND_PORT={effective.frontend_port}")
print(f"BACKEND_PORT={effective.backend_port}")
PYCONFIG
)"
cd "$PROJECT_ROOT/frontend"
[ -d node_modules ] || { echo "Install frontend dependencies explicitly before startup." >&2; exit 1; }
export NEXT_PUBLIC_API_BASE_URL=/api/backend
export BACKEND_API_BASE_URL="http://127.0.0.1:$BACKEND_PORT"
case "${FRONTEND_MODE:-production}" in
    production)
        npm run build
        exec npm start -- --hostname 127.0.0.1 --port "$FRONTEND_PORT"
        ;;
    development)
        # Operator-only development, still no raw LAN listener.
        exec npm run dev -- --hostname 127.0.0.1 --port "$FRONTEND_PORT"
        ;;
    *) echo "FRONTEND_MODE must be production or development" >&2; exit 1 ;;
esac

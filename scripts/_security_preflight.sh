# Shared fail-closed gate for launchers; source after _workspace_paths.sh.
security_preflight() {
    local security_python selected_overall
    security_python="$(get_shared_sglang_python "$PROJECT_ROOT")"
    if [ ! -x "$security_python" ]; then
        echo "Security preflight requires the shared .sglang environment." >&2
        return 1
    fi
    selected_overall="$("$security_python" "$PROJECT_ROOT/scripts/security_admin.py" resolve-overall)" || return 1
    local component_args=()
    if [ -n "${1:-}" ]; then
        component_args=(--component "$1")
        [ -z "${2:-}" ] || component_args+=(--ocr-topology "$2")
    fi
    "$security_python" "$PROJECT_ROOT/scripts/security_admin.py" --overall "$selected_overall" preflight "${component_args[@]}" || return 1
    export LLM_OVERALL_CONFIG="$selected_overall"
}

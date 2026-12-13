#!/usr/bin/env bash
# Universal Multi-Agent Obsidian Memory v2.0 Installer (Linux / macOS)
# Usage: ./setup.sh --vault /path/to/vault [--memory-dir AI_Memory] [--agents auto|all|codex,antigravity,...]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY_BIN="${PYTHON:-python3}"

if ! command -v "$PY_BIN" >/dev/null 2>&1; then
    echo "error: python3 (3.10+) is required." >&2
    exit 1
fi

GLOBAL_ARGS=()
INSTALL_ARGS=(--init-vault)
while [ $# -gt 0 ]; do
    case "$1" in
        --vault|--memory-dir)
            GLOBAL_ARGS+=("$1" "$2")
            shift 2
            ;;
        *)
            if [ -d "$1" ] && [ ${#GLOBAL_ARGS[@]} -eq 0 ]; then
                GLOBAL_ARGS+=(--vault "$1")
            else
                INSTALL_ARGS+=("$1")
            fi
            shift
            ;;
    esac
done

PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}" \
    exec "$PY_BIN" -m obsidian_mem.cli "${GLOBAL_ARGS[@]}" install "${INSTALL_ARGS[@]}"

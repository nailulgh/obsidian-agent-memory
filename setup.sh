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

if [ $# -eq 1 ] && [ -d "$1" ]; then
    PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}" exec "$PY_BIN" -m obsidian_mem.cli --vault "$1" install --init-vault
fi

PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}" exec "$PY_BIN" -m obsidian_mem.cli install --init-vault "$@"

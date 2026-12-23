# Obsidian Agent Memory (v3.0)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+ Stdlib](https://img.shields.io/badge/Python-3.10%2B%20Zero--Deps-blue.svg)](src/obsidian_mem)
[![MCP Ready](https://img.shields.io/badge/MCP-stdio%20server-7C3AED.svg)](src/obsidian_mem/mcp_server.py)
[![Obsidian Markdown](https://img.shields.io/badge/Obsidian-Markdown%20First-6E56CF.svg)](templates/AI_Memory)

**Universal Multi-Agent, Multi-Device Long-Term Memory** — a causal, bi-temporal, local-first memory engine turning any **Obsidian Vault** (synced via Syncthing, Git, or cloud drive) into a conflict-safe shared brain across **Antigravity, OpenAI Codex, Claude Code, Gemini CLI, GitHub Copilot CLI, Hermes, Cursor, OpenCode**, and any MCP / `AGENTS.md`-compatible agent.

> Previously published as `antigravity-obsidian-memory` (`v1.0`) and `obsidian-agent-memory` (`v2.0`).

---

## What's New in v3.0 (Causal Bi-Temporal Multi-Device)

| Challenge | How v3.0 Solves It |
| :--- | :--- |
| Two laptops/agents overwrite the same Markdown file | **Single-writer monthly JSONL event shards** (`_events/<device_id>/YYYY-MM.jsonl`) — zero write conflicts on Syncthing |
| Laptop clock skew after sleep/suspend | **Hybrid Logical Clocks (HLC)** + causal DAG `parents` pointers (Kulkarni et al., 2014) |
| Cloned `config.json` causes colliding writers | **Hardware-bound `device_id`** tied to OS machine fingerprint |
| AI confuses remote host paths/services with local ones | **`[RUNTIME CONTEXT]` self-awareness header** + namespaced `## Device States` + `>24h` stale snapshot warnings |
| Partial `memory_save` wipes existing decisions/tasks | **Patch / OR-Set semantics** + bi-temporal `supersedes` retirement |
| Old Session History outranks active truth in BM25 | **Zone-separated SQLite FTS5** (`active_global` / `device_state` / `history_superseded`, excluded by default) |
| Direct manual edits in Obsidian (e.g., mobile) get overwritten or misattributed | **Slot-anchored Markdown** + SHA mismatch auto-promotion tagged `origin:markdown-direct` + `detected_by:<host>` with dual-detection coalescing |
| Offline concurrent edits to global state silently clobber | **N-way conflict detection (`>= 2` branches)** with explicit WARNING callout, Conservative Abstention, and octopus-merge `memory_resolve` |
| `.sync-conflict` files pollute search/router | Automatic quarantine, router auto-heal, and byte-identical convergent projection |

---

## Quick Start

### Linux / macOS
```bash
git clone https://github.com/nailulgh/obsidian-agent-memory.git
cd obsidian-agent-memory
./setup.sh --vault "/path/to/your/obsidian-vault"
obsidian-mem device --set-id my-laptop --set-role workstation-daily
```

### Windows (PowerShell)
```powershell
.\setup.ps1 -VaultPath "C:\path\to\your\obsidian-vault"
```

---

## Everyday CLI Commands

```bash
obsidian-mem device                                    # Show local hardware-bound device identity
obsidian-mem status                                    # Vault, devices, conflicts, sync status
obsidian-mem router --with-context                     # Grounded router for AI recall
obsidian-mem search "database migration"               # Active truth + device states (excludes history)
obsidian-mem search "old decision" --include-history   # Opt-in historical audit
obsidian-mem read project-alpha --with-context         # Note + head_events + conflict state
obsidian-mem save --project-id project-alpha --agent codex --summary "Updated pool size" --device-state "Local dev: sqlite3" --decision "Use WAL mode"
obsidian-mem resolve project-alpha --current-state "Merged authoritative state"
obsidian-mem reconcile                                 # Apply peer event shards & promote human edits
obsidian-mem migrate --dry-run                         # Preview non-destructive migration of legacy notes
obsidian-mem archive project-old --reason completed
obsidian-mem doctor
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## License

MIT License — Muhammad Nailul Ghufron Majid.

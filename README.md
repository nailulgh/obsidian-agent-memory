# Obsidian Agent Memory (v2.0)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+ Stdlib](https://img.shields.io/badge/Python-3.10%2B%20Zero--Deps-blue.svg)](src/obsidian_mem)
[![MCP Ready](https://img.shields.io/badge/MCP-stdio%20server-7C3AED.svg)](src/obsidian_mem/mcp_server.py)
[![Obsidian Markdown](https://img.shields.io/badge/Obsidian-Markdown%20First-6E56CF.svg)](templates/AI_Memory)

**Universal Multi-Agent Long-Term Memory** that turns any local **Obsidian Vault** into a shared, Markdown-native cognitive brain across **Antigravity, OpenAI Codex, Claude Code, Gemini CLI, GitHub Copilot CLI, Hermes, Cursor, OpenCode**, and any future MCP or `AGENTS.md`-compatible agent.

> Previously published as `antigravity-obsidian-memory` (`v1.0`). Renamed in `v2.0` to reflect full cross-agent interoperability (GitHub automatically redirects old links).

---

## Why v2.0?

| Challenge | How v2.0 Solves It |
| :--- | :--- |
| Different agents ignore each other's config dirs | **Multi-manifest + Declarative Adapter Registry** (`~/.agents/skills`, `AGENTS.md`, MCP) |
| Installing overwrites existing user rules | **Non-destructive managed blocks** (`<!-- BEGIN OBSIDIAN-AGENT-MEMORY -->`) |
| Multiple agents corrupt Markdown tables | **Atomic writes + file locking + auto-rebuilt router** |
| Old decisions get confused with new ones | **Current State Snapshot** separated from append-only **Session History** with `agent:` provenance & `supersedes` |
| Router grows bloated over time | **`archive` tier (`05_Archive/`)** keeps `00_MEMORY_ROUTER.md` compact |
| External `pip` / `node_modules` install failures | **100% Python 3.10+ standard library (0 external dependencies)** |

---

## Architecture (3 Layers)

1. **Layer 1 — Obsidian Vault (100% Pure Markdown):**
   - `00_MEMORY_ROUTER.md` (compact Map of Content)
   - `01_User_Profile/` · `02_Projects_Episodic/` · `03_Knowledge_Semantic/` · `04_Workflows_Procedural/` · `05_Archive/`
   - Auto-detects legacy `Atlas/AI_Memory/` (Ideaverse / v1.0) or creates clean `AI_Memory/`.
2. **Layer 2 — Multi-Agent Adapter Registry:**
   - Native manifests: `plugin.json` (Antigravity), `.claude-plugin/plugin.json` (Claude Code), `gemini-extension.json` (Gemini CLI), `skills/*/SKILL.md` (Agent Skills standard), `rules/AGENTS.md`.
   - Built-in adapters: `universal-skills`, `antigravity`, `codex`, `claude-code`, `gemini-cli`, `copilot-cli`, `hermes`, `cursor`, `opencode`, plus `--custom-agent`.
3. **Layer 3 — Zero-Dependency Engine (`obsidian-mem` CLI + MCP `stdio`):**
   - Tools: `memory_status`, `memory_router`, `memory_search` (SQLite FTS5 BM25), `memory_read`, `memory_save` (Mem0 ADD/UPDATE/NOOP), `memory_archive`.

---

## Quick Start

### Linux / macOS
```bash
git clone https://github.com/nailulgh/obsidian-agent-memory.git
cd obsidian-agent-memory
./setup.sh --vault "/path/to/your/obsidian-vault"
```

### Windows (PowerShell)
```powershell
.\setup.ps1 -VaultPath "C:\path\to\your\obsidian-vault"
```

### Connect a Future / Custom Agent
```bash
obsidian-mem install \
  --custom-agent my-agent \
  --custom-rules ~/.my-agent/AGENTS.md \
  --custom-skills ~/.my-agent/skills \
  --custom-mcp-json ~/.my-agent/mcp.json
```

---

## Everyday CLI Commands

```bash
obsidian-mem status
obsidian-mem router
obsidian-mem search "database migration"
obsidian-mem read project-alpha
obsidian-mem save --project-id project-alpha --agent codex --summary "Added FTS5 search" --decision "Use stdlib sqlite3"
obsidian-mem archive project-old --reason completed
obsidian-mem doctor
obsidian-mem uninstall --agents auto
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## License

MIT License — Muhammad Nailul Ghufron Majid.

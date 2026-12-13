---
title: "SOP Memory Operations (v2.0 Multi-Agent Protocol)"
id: "sop-memory-operations"
memory_type: "procedural"
scope: "global/memory-management"
tags:
  - ai-memory
  - sop
  - mem0
  - multi-agent
status: "active"
last_updated: 2026-01-01
updated_by: "init"
summary: "Cross-agent memory read/write/archive protocol with Current State snapshots, agent provenance, and atomic locking."
---

# SOP Memory Operations (v2.0)

1. **Read Phase (Router First):**
   Always start with `00_MEMORY_ROUTER.md` (MCP `memory_router` or CLI `obsidian-mem router`), then search (`memory_search`) or read (`memory_read`) only the relevant note.
2. **Write Phase (`/save-memory`):**
   Use MCP `memory_save` or CLI `obsidian-mem save` with:
   - stable `project_id`
   - `agent` provenance (e.g., `antigravity`, `codex`, `claude-code`, `copilot-cli`, `hermes`)
   - `current_state` snapshot (replaces top section so agents always read the latest truth)
   - `decisions` and `supersedes` when replacing older choices
   - `next_steps` and `files_changed`
3. **Archive Phase:**
   Move completed or stale projects to `05_Archive/` with `memory_archive` / `obsidian-mem archive` so `00_MEMORY_ROUTER.md` stays compact.
4. **Refactor Resilience:**
   Use Obsidian `[[wikilinks]]` and frontmatter `id:` keys instead of hardcoded OS-specific absolute paths.

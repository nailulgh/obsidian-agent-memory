---
name: save-memory
description: >-
  Save or consolidate session progress, decisions, changed files, and next steps into the shared Obsidian agent memory vault using Mem0 ADD/UPDATE/NOOP logic, Current State snapshots, and agent provenance.
---

# Save Memory (`/save-memory`)

Use this skill whenever the user runs `/save-memory`, says "simpan memori", or asks to save session context for other AI agents.

## Workflow

1. **Identify Project & Agent:**
   - Choose a stable `project_id` slug (check `memory_router` / `obsidian-mem router` first so you reuse existing IDs).
   - Set `agent` to your own identifier (e.g., `antigravity`, `codex`, `claude-code`, `copilot-cli`, `hermes`).
2. **Extract Atomic Facts:**
   - `summary`: 1-2 sentences capturing what changed.
   - `current_state`: the latest truth for the project (replaces the top snapshot).
   - `decisions`: active architectural/technical choices.
   - `supersedes`: any older decisions that are now replaced or invalid.
   - `files_changed`: key files or `[[wikilinks]]`.
   - `next_steps`: concrete remaining actions.
3. **Write Atomically (Preferred Order):**
   - **MCP tool:** call `memory_save(...)`
   - **CLI fallback:** run `obsidian-mem save --project-id <id> --agent <agent> --summary "..." ...`
   - **Pure Markdown fallback:** update the note under `02_Projects_Episodic/` following `SOP_Memory_Operations.md` and keep `## Current State & Active Decisions` separate from `## Session History`.
4. **Confirm Concisely:** Report the action (`ADD` / `UPDATE` / `NOOP`), note path, and next steps.

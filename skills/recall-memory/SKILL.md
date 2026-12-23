---
name: recall-memory
description: >-
  Recall prior user preferences, project state, and architectural decisions from the shared Obsidian agent memory vault (v3.0) with runtime grounding, zone-separated FTS5 search, and conflict detection.
---

# Recall Memory (v3.0)

Use this skill when starting a new session, switching projects, or whenever prior decisions may exist from another AI agent or device.

## Workflow

1. **Read Runtime Context & Compact Router First:**
   - **MCP tool:** call `memory_router()` (returns `[RUNTIME CONTEXT]` + `00_MEMORY_ROUTER.md`).
   - **CLI fallback:** run `obsidian-mem router --with-context`.
2. **Search Active Truth First (Zone-Separated FTS5):**
   - **MCP tool:** call `memory_search(query="...", include_archive=false, include_history=false)`.
   - **CLI fallback:** run `obsidian-mem search "<query>"`.
   - Pass `include_history=true` / `--include-history` **only** when explicitly auditing past sessions or superseded decisions.
3. **Load Only Relevant Notes:**
   - **MCP tool:** call `memory_read(identifier="<id-or-stem>")` (also note `head_events` if you plan to update the note).
   - **CLI fallback:** run `obsidian-mem read --with-context <id-or-stem>`.
4. **Grounding & Conflict Abstention:**
   - Treat `[device:<current_device>]` as local; treat `[device:<other>]` as **remote machine state**.
   - Entries tagged `origin:markdown-direct` came from a direct Markdown edit (e.g., Obsidian on phone/desktop); `detected_by` only indicates which host ingested the file change.
   - Verify stale snapshots (`>24h`) live before taking actions.
   - If a note displays `UNRESOLVED MULTI-DEVICE CONFLICT` or `status: conflict`, **do not guess** — surface the conflicting branches and ask the user or invoke `memory_resolve`.

---
name: recall-memory
description: >-
  Recall prior user preferences, project state, and architectural decisions from the shared Obsidian agent memory vault using the compact router and SQLite FTS5 search.
---

# Recall Memory

Use this skill when starting a new session, switching projects, or whenever prior decisions may exist from another AI agent.

## Workflow

1. **Read the Compact Router First:**
   - **MCP tool:** call `memory_router()`
   - **CLI fallback:** run `obsidian-mem router`
2. **Search if Needed:**
   - **MCP tool:** call `memory_search(query="...", include_archive=false)`
   - **CLI fallback:** run `obsidian-mem search "<query>"`
3. **Load Only Relevant Notes:**
   - **MCP tool:** call `memory_read(identifier="<id-or-stem>")`
   - **CLI fallback:** run `obsidian-mem read <id-or-stem>`
4. **Prioritize Current Truth:** Treat `## Current State & Active Decisions` as authoritative over older entries in `## Session History`, noting `supersedes` and `updated_by` provenance.

# Workspace Rule: Ideaverse Memory Integration (v3.0)

- **Central Long-Term Memory Location:** `Atlas/AI_Memory/` (relative to vault root: `./Atlas/AI_Memory/`).
- **Memory Router & Grounding:** Always inspect `[RUNTIME CONTEXT]` + `Atlas/AI_Memory/00_MEMORY_ROUTER.md` via MCP `memory_router` or `obsidian-mem router --with-context` first. Do not treat `[device:<other>]` as local state, and note that `origin:markdown-direct` indicates a direct Markdown edit (`detected_by` only names which host ingested it).
- **Auto-Summarize (`/save-memory`):** Use MCP `memory_save` or `obsidian-mem save` separating `current_state` (global) vs `device_state` (local host), sending only incremental deltas (`decisions`, `supersedes`, `next_steps`, `completed_steps`).
- **Conflicts:** Never guess on `UNRESOLVED MULTI-DEVICE CONFLICT`; invoke MCP `memory_resolve` (`obsidian-mem resolve`) or confirm with the user.
- **Refactor & Path Resilience:** Use Obsidian `[[wikilinks]]` and stable metadata `id:` tags instead of OS-specific hardcoded paths.

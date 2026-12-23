# Universal Rule: Shared Obsidian Agent Memory (v3.0)

- **Router First + Grounding:** Before starting a task or switching context, call MCP `memory_router` (or CLI `obsidian-mem router --with-context`). Obey `[RUNTIME CONTEXT]`: treat `[device:<current>]` as local, `[device:<other>]` as remote machine state, and `origin:markdown-direct` as a direct Markdown edit (`detected_by` only names the ingesting host).
- **Active Search First:** Use MCP `memory_search` (or `obsidian-mem search <query>`) with `include_history=false` by default so superseded history never outranks active truth.
- **Save Memory (`/save-memory`):** Use MCP `memory_save` (or `obsidian-mem save`). Always provide:
  - `project_id` (stable slug) and `agent` (e.g., `antigravity`, `codex`, `claude-code`, `copilot-cli`, `hermes`)
  - `summary` and incremental `decisions`, `supersedes`, `next_steps`, `completed_steps`, `files_changed`
  - `current_state` only when updating shared global truth (omitting preserves previous state)
  - `device_state` for host-local paths, services, containers, or hardware telemetry
  - `base_event_id` when updating after `memory_read`
- **Conflict Safety:** If a note displays `UNRESOLVED MULTI-DEVICE CONFLICT` or `status: conflict`, abstain from guessing and ask the user or resolve via MCP `memory_resolve` (`obsidian-mem resolve`). Never manually edit `_events/` or `00_MEMORY_ROUTER.md`.
- **Refactor Resilience:** Reference Obsidian notes using `[[wikilinks]]` and stable frontmatter `id:` tags rather than hardcoded OS-specific absolute paths.

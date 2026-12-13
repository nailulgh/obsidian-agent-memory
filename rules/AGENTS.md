# Universal Rule: Shared Obsidian Agent Memory (v2.0)

- **Router First (Save Tokens):** Before starting a task or switching context, read `00_MEMORY_ROUTER.md` (via MCP `memory_router` or CLI `obsidian-mem router`). Load only the note relevant to your current task.
- **Search Before Asking:** Use MCP `memory_search` (or `obsidian-mem search <query>`) to check prior decisions and architecture before asking the user to repeat context.
- **Save Memory (`/save-memory`):** When asked to save/summarize session progress, use MCP `memory_save` (or `obsidian-mem save`). Always include:
  - `project_id` (stable slug)
  - `agent` (your agent name, e.g., `antigravity`, `codex`, `claude-code`, `copilot-cli`, `hermes`)
  - `summary` and `current_state`
  - `decisions`, `supersedes` (when replacing older decisions), `files_changed`, and `next_steps`
- **Current Truth vs History:** Never erase `## Session History`; keep `## Current State & Active Decisions` updated so any future agent reads the latest truth first.
- **Atomic Updates:** Prefer MCP tools or `obsidian-mem` CLI over manual edits to `00_MEMORY_ROUTER.md` so concurrent agents never corrupt the index.
- **Refactor Resilience:** Reference Obsidian notes using `[[wikilinks]]` and stable frontmatter `id:` tags rather than hardcoded OS-specific absolute paths.

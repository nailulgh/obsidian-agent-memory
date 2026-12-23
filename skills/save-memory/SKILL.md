---
name: save-memory
description: >-
  Save or consolidate session progress, global decisions, device-local state, and next steps into the shared Obsidian agent memory vault (v3.0) via single-writer causal event log with HLC ordering and bi-temporal supersedes.
---

# Save Memory (`/save-memory`, v3.0)

Use this skill whenever the user runs `/save-memory`, says "simpan memori", or asks to save session context for other AI agents or devices.

## Workflow

1. **Identify Project, Agent & Scope:**
   - Choose a stable `project_id` slug (check `memory_router` / `obsidian-mem router` first so you reuse existing IDs).
   - Set `agent` to your own identifier (e.g., `antigravity`, `codex`, `claude-code`, `copilot-cli`, `hermes`).
   - If you previously called `memory_read`, pass the observed `head_events[0]` as `base_event_id` for stale-read conflict protection.
2. **Separate Global vs Device-Local Facts (Incremental Deltas Only):**
   - `summary`: 1-2 sentences capturing what changed.
   - `current_state`: **shared global truth** (omit if unchanged — v3.0 preserves prior global state!).
   - `device_state`: **host-local paths, running services, containers, or telemetry** scoped strictly to this machine.
   - `fact_type`: `decision` | `state` | `telemetry`.
   - `decisions`: only **new** decisions to upsert.
   - `supersedes`: older decisions being retired from `Active Decisions`.
   - `next_steps` / `completed_steps`: only newly added or newly finished tasks.
   - `files_changed`: key files or `[[wikilinks]]`.
3. **Write via Engine (Preferred Order):**
   - **MCP tool:** call `memory_save(...)`
   - **CLI fallback:** run `obsidian-mem save --project-id <id> --agent <agent> --summary "..." [--device-state "..."] ...`
   - **Resolve multi-device conflicts:** use `memory_resolve(...)` or `obsidian-mem resolve <project-id> --current-state "..."`.
   - Never edit `_events/` or `00_MEMORY_ROUTER.md` manually.
4. **Confirm Concisely:** Report `action` (`ADD` / `UPDATE` / `NOOP`), `device_id`, `event_id`, note path, and whether `has_conflict` is `false`.

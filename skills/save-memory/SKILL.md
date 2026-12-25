---
name: save-memory
description: >-
  Save or consolidate session progress, global decisions, device-local state, and next steps into the shared Obsidian agent memory vault (v3.2) with secret redaction, trust/source tiers, HLC ordering, and bi-temporal supersedes.
---

# Save Memory (`/save-memory`, v3.2)

Use this skill whenever the user runs `/save-memory`, says "simpan memori", or asks to save session context for other AI agents or devices.

## Workflow

1. **Identify Project, Agent, Source & Scope:**
   - Choose a stable `project_id` slug (check `memory_router` / `obsidian-mem router` first so you reuse existing IDs).
   - Set `agent` to your own identifier (e.g., `antigravity`, `codex`, `claude-code`, `copilot-cli`, `hermes`).
   - Set `source` accurately: `user` (direct user decision/instruction), `tool` (verified local observation, default), or `external`/`web` (untrusted web/doc summary — isolated under *Unverified External Notes* and blocked from superseding active decisions).
   - If you previously called `memory_read`, pass the observed `head_events[0]` as `base_event_id`.
2. **Separate Global vs Device-Local Facts (Incremental Deltas Only):**
   - `summary`: 1-2 sentences capturing what changed.
   - `current_state`: **shared global truth** (omit if unchanged — preserves prior global state).
   - `device_state`: **host-local paths, running services, containers, or telemetry** scoped strictly to this machine.
   - `decisions` / `supersedes` / `next_steps` / `completed_steps` / `files_changed`: incremental deltas only.
   - Never include raw credentials/API keys (the engine also runs automatic pre-write secret redaction).
3. **Write via Engine:**
   - **MCP tool:** call `memory_save(...)`
   - **CLI fallback:** run `obsidian-mem save --project-id <id> --agent <agent> --source <user|tool|external> --summary "..." [--device-state "..."] ...`
   - **Resolve multi-device conflicts:** use `memory_resolve(...)` or `obsidian-mem resolve <project-id> --current-state "..."`.
   - **Promote voice drafts:** use `obsidian-mem promote-draft <draft-id> --project-id <id>` (or the `/ui` Voice Drafts tab).
   - Never edit `_events/` or `00_MEMORY_ROUTER.md` manually.
4. **Confirm Concisely:** Report `action`, `source`, `device_id`, `event_id`, `secrets_redacted`, note path, and `has_conflict`.

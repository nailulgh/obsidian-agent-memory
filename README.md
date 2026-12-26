# Obsidian Agent Memory (v3.2)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+ Stdlib](https://img.shields.io/badge/Python-3.10%2B%20Zero--Deps-blue.svg)](src/obsidian_mem)
[![MCP Ready](https://img.shields.io/badge/MCP-stdio%20%26%20HTTP-7C3AED.svg)](src/obsidian_mem/mcp_server.py)
[![OpenAPI 3.1](https://img.shields.io/badge/OpenAPI-3.1.0-10B981.svg)](src/obsidian_mem/http_server.py)
[![Obsidian Markdown](https://img.shields.io/badge/Obsidian-Markdown%20First-6E56CF.svg)](templates/AI_Memory)

**Universal Multi-Agent, Multi-Device Long-Term Memory** — a causal, bi-temporal, local-first memory engine turning any **Obsidian Vault** (synced via Syncthing, Git, or cloud drive) into a conflict-safe shared brain across **Antigravity, OpenAI Codex, Claude Code, Gemini CLI, GitHub Copilot CLI, Hermes, Cursor, OpenCode, Open WebUI**, and mobile/tablet clients via the built-in **HTTP/MCP/OpenAPI 3.1 Gateway**.

---

## Key Features (v3.2)

| Capability | How It Works |
| :--- | :--- |
| **Conflict-free multi-device sync** | Single-writer monthly JSONL event shards (`_events/<device_id>/YYYY-MM.jsonl`) + Hybrid Logical Clocks (HLC) + causal DAG `parents` |
| **Hardware-bound identity** | Local `device_id` bound to OS machine fingerprint (auto-forks cloned configs) |
| **Honest Markdown-edit provenance** | Direct Obsidian edits auto-promote as `origin:markdown-direct` with `detected_by:<host>` and dual-detection coalescing |
| **N-way conflict detection & UI** | Concurrent global state forks list all `N >= 2` branches, resolved via `memory_resolve` or the built-in `/ui` conflict resolver |
| **Anti-poisoning trust gate** | `source`: `user` / `human-obsidian` / `tool` / `external` (`web`) — untrusted external notes cannot supersede active decisions or overwrite global truth, and carry lower BM25 weight (`0.6x`) |
| **Pre-write secret redaction** | Automatically scrubs PEM keys, AWS/GitHub/OpenAI/Google/Telegram tokens, and Bearer tokens before writing to JSONL or Markdown |
| **Incremental FTS5 & compaction** | `memory_meta` diff indexing skips unchanged notes; `obsidian-mem compact` gzips old shards belonging strictly to the local device |
| **Voice-to-draft & Tactiq transcript pipeline (`_drafts/`)** | `obsidian-mem ingest-transcript` ingests Tactiq/plain `.txt`/`.md` transcripts instantaneously (speaker labels, timestamps, participants, content-hash safe naming, complementary audio gap detection); `obsidian-mem ingest-voice` transcribes `mem-*`/`meet-*` audio (or targeted `--file --start-sec --end-sec --attach-to-draft` slices) via pluggable `whisper-cpp` (+ Silero VAD + dynamic router prompt) or OpenAI-compatible STT with `redact_secrets()`, isolated until promoted |
| **Dead wikilinks audit** | `obsidian-mem doctor` reports unresolved `[[wikilinks]]` across active notes as advisory warnings (resolving attachments & YAML `aliases`, ignoring code blocks/placeholders, `--include-archive` opt-in) |
| **Zero-dependency HTTP/MCP/OpenAPI gateway** | `obsidian-mem serve-http` exposes `POST /mcp`, `GET /openapi.json` (Open WebUI ready), `/v1/*`, streaming `POST /v1/voice/upload`, `/v1/drafts*`, and `/ui` with CIDR allowlist, dual-scope `READ`/`WRITE` Bearer auth, and `archive` disabled over HTTP by default |

---

## Quick Start

### Linux / macOS
```bash
git clone https://github.com/nailulgh/obsidian-agent-memory.git
cd obsidian-agent-memory
./setup.sh --vault "/path/to/your/obsidian-vault"
obsidian-mem device --set-id my-laptop --set-role workstation
```

### Windows (PowerShell)
```powershell
.\setup.ps1 -VaultPath "C:\path\to\your\obsidian-vault"
```

### Optional 24/7 HTTP / MCP / OpenAPI Gateway (for Mobile / Open WebUI / Monitoring)
```bash
export OBSIDIAN_MEM_READ_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export OBSIDIAN_MEM_WRITE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
obsidian-mem serve-http --host 0.0.0.0 --port 8787
```
- Allowed CIDRs default to loopback (`127.0.0.0/8`, `::1/128`), Tailscale (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`), and private Docker bridges (`172.16.0.0/12`).
- Import `http://<gateway-host>:8787/openapi.json` into Open WebUI as a Tool Server with your Bearer token.
- Send `X-Client-Device: <phone-or-client-slug>` so remote device states remain isolated from the gateway host.

---

## Everyday CLI Commands

```bash
obsidian-mem device                                              # Show local hardware-bound device identity
obsidian-mem status                                              # Vault, devices, conflicts, sync status
obsidian-mem router --with-context                               # Grounded router for AI recall
obsidian-mem search "database migration"                         # Incremental zone-separated FTS5 search
obsidian-mem search "old decision" --include-history             # Opt-in historical audit
obsidian-mem read project-alpha --with-context                   # Note + head_events + conflict state
obsidian-mem save --project-id project-alpha --agent codex --source user --summary "Adopted WAL" --decision "Use WAL mode"
obsidian-mem resolve project-alpha --current-state "Merged authoritative state"
obsidian-mem compact --older-than-months 12 --dry-run            # Preview single-writer shard compaction
obsidian-mem ingest-voice --voice-dir ./Rekaman_Suara --dry-run  # Preview mem-/meet- audio files to transcribe
obsidian-mem ingest-transcript --transcript-dir ./Transkrip --voice-dir ./Rekaman_Suara  # Instant Tactiq/text ingest + gap check
obsidian-mem ingest-voice --file ./Rekaman_Suara/meet.m4a --start-sec 00:00 --end-sec 26:00 --attach-to-draft <draft-id>  # Complement gap slice
obsidian-mem drafts                                              # List isolated voice drafts pending review
obsidian-mem promote-draft <draft-id> --project-id project-alpha # Promote reviewed draft as source=user
obsidian-mem doctor [--include-archive]                          # Health check + advisory dead wikilinks audit
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## License

MIT License — Muhammad Nailul Ghufron Majid.

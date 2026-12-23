"""Zero-dependency Model Context Protocol (MCP) server over stdio (JSON-RPC 2.0, v3.0)."""

from __future__ import annotations

import json
import sys
from typing import Any

from . import APP_NAME, __version__
from .core import MemoryStore


PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_status",
        "description": "Show Obsidian memory vault path, device identity, conflict counts, active/archived counts, and index location.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "memory_router",
        "description": "Read [RUNTIME CONTEXT] + 00_MEMORY_ROUTER.md (compact Map of Content). Always call this first before loading project notes.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "memory_search",
        "description": "Search active Obsidian AI memory zones using zone-separated SQLite FTS5 BM25 ranking (excludes Session History & superseded decisions by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query keywords."},
                "limit": {"type": "integer", "description": "Max results (default 8).", "default": 8},
                "include_archive": {"type": "boolean", "description": "Include 05_Archive notes.", "default": False},
                "include_history": {"type": "boolean", "description": "Include Session History & superseded decisions.", "default": False},
                "device_filter": {"type": "string", "description": "Optional device_id filter for device_state hits."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_read",
        "description": "Read a specific memory note with [RUNTIME CONTEXT], head_events, and conflict metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "identifier": {"type": "string", "description": "Note id, filename stem, or relative path."}
            },
            "required": ["identifier"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_save",
        "description": (
            "Save or update a memory note via v3.0 single-writer causal event log with HLC ordering, "
            "device/agent provenance, partial-update preservation, and bi-temporal decision lifecycle."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Stable slug/id (e.g., project-obsidian-memory)."},
                "title": {"type": "string", "description": "Human-readable note title."},
                "summary": {"type": "string", "description": "Concise 1-2 sentence executive summary."},
                "agent": {"type": "string", "description": "Agent name for provenance (e.g., codex, claude-code, antigravity, hermes)."},
                "current_state": {"type": "string", "description": "Global truth snapshot (optional; omitting preserves existing global state)."},
                "device_state": {"type": "string", "description": "Host-local state snapshot (paths, containers, hardware) isolated to this device."},
                "fact_type": {"type": "string", "enum": ["decision", "state", "telemetry"], "default": "state"},
                "source": {"type": "string", "enum": ["user", "tool", "external", "web"], "default": "tool", "description": "Trust tier: user | tool | external/web (external cannot supersede decisions or overwrite global state)."},
                "decisions": {"type": "array", "items": {"type": "string"}, "description": "Incremental active decisions to upsert."},
                "supersedes": {"type": "array", "items": {"type": "string"}, "description": "Earlier decisions to retire from Active Decisions."},
                "next_steps": {"type": "array", "items": {"type": "string"}, "description": "New open next steps to add."},
                "completed_steps": {"type": "array", "items": {"type": "string"}, "description": "Completed steps to remove from open Next Steps."},
                "files_changed": {"type": "array", "items": {"type": "string"}, "description": "Files or wikilinks changed."},
                "status": {"type": "string", "description": "Lifecycle status (active, completed, paused, reference).", "default": "active"},
                "tier": {"type": "string", "enum": ["profile", "episodic", "semantic", "procedural"], "default": "episodic"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "base_event_id": {"type": "string", "description": "Optional head event ID observed during memory_read (stale-read conflict guard)."},
            },
            "required": ["project_id", "summary"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_resolve",
        "description": "Resolve an N-way unresolved multi-device conflict by merging all concurrent DAG heads into one authoritative global state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Project ID showing unresolved conflict."},
                "current_state": {"type": "string", "description": "Merged authoritative global state."},
                "summary": {"type": "string", "description": "Optional updated executive summary."},
                "decisions": {"type": "array", "items": {"type": "string"}},
                "supersedes": {"type": "array", "items": {"type": "string"}},
                "next_steps": {"type": "array", "items": {"type": "string"}},
                "completed_steps": {"type": "array", "items": {"type": "string"}},
                "status": {"type": "string", "default": "active"},
                "agent": {"type": "string", "default": "mcp-client"},
            },
            "required": ["project_id", "current_state"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_archive",
        "description": "Move a completed/stale memory note into 05_Archive/ via causal event and refresh 00_MEMORY_ROUTER.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "identifier": {"type": "string", "description": "Note id or filename to archive."},
                "reason": {"type": "string", "description": "Archive reason.", "default": "completed"},
                "agent": {"type": "string", "default": "mcp-client"},
            },
            "required": ["identifier"],
            "additionalProperties": False,
        },
    },
]


def _text_result(payload: Any, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2, ensure_ascii=False)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def dispatch_tool(store: MemoryStore, name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == "memory_status":
            return _text_result(store.status())
        if name == "memory_router":
            ctx = store.format_runtime_context()
            return _text_result(ctx + "\n\n---\n\n" + store.read_router())
        if name == "memory_search":
            hits = store.search(
                query=str(args.get("query", "")),
                limit=int(args.get("limit", 8)),
                include_archive=bool(args.get("include_archive", False)),
                include_history=bool(args.get("include_history", False)),
                device_filter=args.get("device_filter"),
            )
            payload = {
                "runtime_context": store.format_runtime_context(),
                "results": hits,
            }
            return _text_result(payload)
        if name == "memory_read":
            return _text_result(store.read(str(args["identifier"])))
        if name == "memory_save":
            return _text_result(
                store.save(
                    project_id=str(args["project_id"]),
                    title=args.get("title"),
                    summary=str(args["summary"]),
                    agent=str(args.get("agent", "mcp-client")),
                    current_state=args.get("current_state"),
                    device_state=args.get("device_state"),
                    fact_type=str(args.get("fact_type", "state")),
                    source=str(args.get("source", "tool")),
                    decisions=args.get("decisions"),
                    supersedes=args.get("supersedes"),
                    next_steps=args.get("next_steps"),
                    completed_steps=args.get("completed_steps"),
                    files_changed=args.get("files_changed"),
                    status=str(args.get("status", "active")),
                    tier=str(args.get("tier", "episodic")),
                    tags=args.get("tags"),
                    base_event_id=args.get("base_event_id"),
                    client_device=args.get("client_device"),
                    via_gateway=args.get("via_gateway"),
                )
            )
        if name == "memory_resolve":
            return _text_result(
                store.resolve(
                    project_id=str(args["project_id"]),
                    current_state=str(args["current_state"]),
                    summary=args.get("summary"),
                    decisions=args.get("decisions"),
                    supersedes=args.get("supersedes"),
                    next_steps=args.get("next_steps"),
                    completed_steps=args.get("completed_steps"),
                    status=str(args.get("status", "active")),
                    agent=str(args.get("agent", "mcp-client")),
                    client_device=args.get("client_device"),
                    via_gateway=args.get("via_gateway"),
                )
            )
        if name == "memory_archive":
            return _text_result(
                store.archive(
                    identifier=str(args["identifier"]),
                    reason=str(args.get("reason", "completed")),
                    agent=str(args.get("agent", "mcp-client")),
                )
            )
        return _text_result(f"Unknown tool: {name}", is_error=True)
    except Exception as exc:
        return _text_result(f"Error executing {name}: {exc}", is_error=True)


def handle_request(store: MemoryStore, request: dict[str, Any]) -> dict[str, Any] | None:
    req_id = request.get("id")
    method = request.get("method", "")
    params = request.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": APP_NAME, "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": dispatch_tool(store, tool_name, tool_args),
        }
    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(vault_path: str | None = None, memory_subdir: str | None = None) -> int:
    store = MemoryStore(vault_path=vault_path, memory_subdir=memory_subdir)
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        response = handle_request(store, req)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())

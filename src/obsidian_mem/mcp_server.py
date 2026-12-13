"""Zero-dependency Model Context Protocol (MCP) server over stdio (JSON-RPC 2.0)."""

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
        "description": "Show Obsidian memory vault path, active/archived note counts, and index location.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "memory_router",
        "description": "Read 00_MEMORY_ROUTER.md (compact Map of Content). Always call this first before loading project notes.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "memory_search",
        "description": "Search across Obsidian AI memory notes using SQLite FTS5 BM25 ranking.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query keywords."},
                "limit": {"type": "integer", "description": "Max results (default 8).", "default": 8},
                "include_archive": {"type": "boolean", "description": "Include 05_Archive notes.", "default": False},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_read",
        "description": "Read a specific memory note by id, basename, or relative path.",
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
            "Save or update a memory note using Mem0 ADD/UPDATE/NOOP logic, atomic writes, file locking, "
            "agent provenance, Current State snapshot, and automatic 00_MEMORY_ROUTER.md regeneration."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Stable slug/id (e.g., project-obsidian-memory)."},
                "title": {"type": "string", "description": "Human-readable note title."},
                "summary": {"type": "string", "description": "Concise 1-2 sentence executive summary."},
                "agent": {"type": "string", "description": "Agent name for provenance (e.g., codex, claude-code, antigravity, hermes)."},
                "current_state": {"type": "string", "description": "Current truth snapshot replacing the top section."},
                "decisions": {"type": "array", "items": {"type": "string"}, "description": "Active architectural/key decisions."},
                "supersedes": {"type": "array", "items": {"type": "string"}, "description": "Earlier decisions replaced by this update."},
                "next_steps": {"type": "array", "items": {"type": "string"}, "description": "Open next steps."},
                "files_changed": {"type": "array", "items": {"type": "string"}, "description": "Files or wikilinks changed."},
                "status": {"type": "string", "description": "Lifecycle status (active, completed, paused, reference).", "default": "active"},
                "tier": {"type": "string", "enum": ["profile", "episodic", "semantic", "procedural"], "default": "episodic"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["project_id", "summary"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_archive",
        "description": "Move a completed/stale memory note into 05_Archive/ and refresh 00_MEMORY_ROUTER.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "identifier": {"type": "string", "description": "Note id or filename to archive."},
                "reason": {"type": "string", "description": "Archive reason.", "default": "completed"},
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
            return _text_result(store.read_router())
        if name == "memory_search":
            return _text_result(
                store.search(
                    query=str(args.get("query", "")),
                    limit=int(args.get("limit", 8)),
                    include_archive=bool(args.get("include_archive", False)),
                )
            )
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
                    decisions=args.get("decisions"),
                    supersedes=args.get("supersedes"),
                    next_steps=args.get("next_steps"),
                    files_changed=args.get("files_changed"),
                    status=str(args.get("status", "active")),
                    tier=str(args.get("tier", "episodic")),
                    tags=args.get("tags"),
                )
            )
        if name == "memory_archive":
            return _text_result(
                store.archive(
                    identifier=str(args["identifier"]),
                    reason=str(args.get("reason", "completed")),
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

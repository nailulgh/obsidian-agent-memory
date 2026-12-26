"""Unified CLI for obsidian-agent-memory v3.2 (Causal Bi-Temporal Multi-Device + Voice Drafts)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import APP_NAME, __version__
from .adapters import (
    AgentAdapter,
    build_agent_registry,
    detect_agents,
    install_adapter,
    install_cli_shim,
    render_managed_rule,
    uninstall_adapter,
)
from .core import MemoryStore, load_config, save_config
from .device import ensure_device_identity
from .mcp_server import serve_stdio


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _emit(data: Any, as_json: bool = False) -> None:
    if isinstance(data, str) and not as_json:
        print(data)
        return
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _resolve_target_agents(requested: str | None) -> list[str]:
    registry = build_agent_registry()
    if not requested or requested == "auto":
        return detect_agents()
    if requested == "all":
        return list(registry.keys())
    names = [n.strip() for n in requested.split(",") if n.strip()]
    unknown = [n for n in names if n not in registry]
    if unknown:
        raise ValueError(f"Unknown agent(s): {', '.join(unknown)}. Valid: {', '.join(registry)}")
    return names


def cmd_init(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    template_dir = _repo_root() / "templates" / "AI_Memory"
    res = store.init(template_dir=template_dir)
    _emit(res, as_json=True)
    return 0


def cmd_device(args: argparse.Namespace) -> int:
    ident = ensure_device_identity(
        set_id=args.set_id,
        set_role=args.set_role,
        persist=True,
    )
    _emit(ident, as_json=True)
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    repo_root = _repo_root()
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    if args.init_vault or not store.memory_dir.exists():
        store.init(template_dir=repo_root / "templates" / "AI_Memory")

    ident = ensure_device_identity(
        set_id=args.device_id,
        set_role=args.device_role,
        persist=True,
    )

    cfg = load_config()
    cfg["vault_path"] = str(store.vault_path)
    cfg["memory_dir"] = str(store.memory_dir)
    cfg["memory_subdir"] = (
        str(store.memory_dir.relative_to(store.vault_path))
        if store.memory_dir.is_relative_to(store.vault_path)
        else ""
    )
    cfg["repo_root"] = str(repo_root)
    cfg["device_id"] = ident["device_id"]
    cfg["device_role"] = ident["device_role"]
    cfg["hardware_fingerprint"] = ident["hardware_fingerprint"]
    save_config(cfg)

    sop_path = store.memory_dir / "04_Workflows_Procedural" / "SOP_Memory_Operations.md"
    rule_block = render_managed_rule(store.memory_dir, store.router_path, sop_path)
    registry = build_agent_registry()
    targets = _resolve_target_agents(args.agents)

    results: list[dict[str, Any]] = []
    for name in targets:
        results.append(
            install_adapter(
                registry[name],
                repo_root=repo_root,
                memory_dir=store.memory_dir,
                rule_block=rule_block,
                register_mcp=not args.no_mcp,
            )
        )

    if args.custom_agent:
        custom = AgentAdapter(
            name=args.custom_agent,
            display_name=f"Custom ({args.custom_agent})",
            rules_file=Path(args.custom_rules).expanduser() if args.custom_rules else None,
            skills_dir=Path(args.custom_skills).expanduser() if args.custom_skills else None,
            mcp_json_file=Path(args.custom_mcp_json).expanduser() if args.custom_mcp_json else None,
            mcp_json_key=args.custom_mcp_key,
        )
        results.append(
            install_adapter(
                custom,
                repo_root=repo_root,
                memory_dir=store.memory_dir,
                rule_block=rule_block,
                register_mcp=not args.no_mcp,
            )
        )

    shim = None
    if not args.no_cli_shim:
        shim = str(install_cli_shim(repo_root))

    _emit(
        {
            "version": __version__,
            "device_id": ident["device_id"],
            "device_role": ident["device_role"],
            "vault_path": str(store.vault_path),
            "memory_dir": str(store.memory_dir),
            "cli_shim": shim,
            "agents": results,
        },
        as_json=True,
    )
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    repo_root = _repo_root()
    registry = build_agent_registry()
    targets = _resolve_target_agents(args.agents)
    results = [uninstall_adapter(registry[name], repo_root) for name in targets]
    _emit({"uninstalled": results}, as_json=True)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    info = store.status()
    info["detected_agents"] = detect_agents()
    info["version"] = __version__
    _emit(info, as_json=True)
    return 0


def cmd_router(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    if args.rebuild:
        store.rebuild_router()
    text = store.read_router()
    if args.with_context:
        text = store.format_runtime_context() + "\n\n---\n\n" + text
    _emit(text, as_json=False)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.search(
        args.query,
        limit=args.limit,
        include_archive=args.include_archive,
        include_history=args.include_history,
        device_filter=args.device,
    )
    _emit(res, as_json=True)
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.read(args.identifier)
    if args.json:
        _emit(res, as_json=True)
        return 0
    text = res["content"]
    if args.with_context:
        text = res["runtime_context"] + "\n\n---\n\n" + text
    _emit(text, as_json=False)
    return 0


def cmd_save(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.save(
        project_id=args.project_id,
        title=args.title,
        summary=args.summary,
        agent=args.agent,
        current_state=args.current_state,
        device_state=args.device_state,
        fact_type=args.fact_type,
        source=args.source,
        decisions=args.decision,
        supersedes=args.supersedes,
        next_steps=args.next_step,
        completed_steps=args.completed_step,
        files_changed=args.file,
        status=args.status,
        tier=args.tier,
        tags=args.tag,
        base_event_id=args.base_event_id,
    )
    _emit(res, as_json=True)
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.resolve(
        project_id=args.project_id,
        current_state=args.current_state,
        summary=args.summary,
        decisions=args.decision,
        supersedes=args.supersedes,
        next_steps=args.next_step,
        completed_steps=args.completed_step,
        status=args.status,
        agent=args.agent,
    )
    _emit(res, as_json=True)
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.reconcile()
    _emit(res, as_json=True)
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.migrate(dry_run=args.dry_run)
    _emit(res, as_json=True)
    return 0


def cmd_compact(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.compact(older_than_months=args.older_than_months, dry_run=args.dry_run)
    _emit(res, as_json=True)
    return 0


def cmd_serve_http(args: argparse.Namespace) -> int:
    from .http_server import DEFAULT_ALLOW_CIDRS, serve_http

    cidrs = args.allow_cidr if args.allow_cidr else list(DEFAULT_ALLOW_CIDRS)
    return serve_http(
        host=args.host,
        port=args.port,
        vault_path=args.vault,
        memory_subdir=args.memory_dir,
        allow_cidrs=cidrs,
        allow_archive=args.allow_http_archive,
        allow_insecure_no_auth=args.insecure_no_auth,
        voice_dir=args.voice_dir,
    )


def cmd_ingest_voice(args: argparse.Namespace) -> int:
    from .voice import ingest_single_audio_complement, ingest_voice_directory, parse_time_spec

    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    if args.file:
        res = ingest_single_audio_complement(
            store,
            args.file,
            attach_to_draft=args.attach_to_draft,
            start_sec=parse_time_spec(args.start_sec),
            end_sec=parse_time_spec(args.end_sec),
            backend=args.backend,
            whisper_bin=args.whisper_bin,
            whisper_model=args.whisper_model,
            vad_model=args.vad_model,
            api_url=args.api_url,
            api_model=args.api_model,
            language=args.language,
            threads=args.threads,
            chunk_minutes=args.chunk_minutes,
        )
        _emit(res, as_json=True)
        return 0

    voice_dir = Path(args.voice_dir).expanduser() if args.voice_dir else (store.vault_path / "Rekaman_Suara")
    prefixes = tuple(p.strip() for p in args.prefixes.split(",") if p.strip())
    res = ingest_voice_directory(
        store,
        voice_dir,
        prefixes=prefixes,
        backend=args.backend,
        whisper_bin=args.whisper_bin,
        whisper_model=args.whisper_model,
        vad_model=args.vad_model,
        api_url=args.api_url,
        api_model=args.api_model,
        language=args.language,
        threads=args.threads,
        chunk_minutes=args.chunk_minutes,
        min_age_seconds=args.min_age,
        summarize_ollama_url=args.summarize_ollama_url,
        summarize_ollama_model=args.summarize_ollama_model,
        force=args.force,
        dry_run=args.dry_run,
    )
    _emit(res, as_json=True)
    return 0 if not res["errors"] else 1


def cmd_ingest_transcript(args: argparse.Namespace) -> int:
    from .voice import ingest_transcript_directory

    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    if args.transcript_dir:
        tdir = Path(args.transcript_dir).expanduser()
    elif os.environ.get("OBSIDIAN_MEM_TRANSCRIPT_DIR"):
        tdir = Path(os.environ["OBSIDIAN_MEM_TRANSCRIPT_DIR"]).expanduser()
    else:
        tdir = store.vault_path / "Transkrip"
    if args.voice_dir:
        vdir: Path | None = Path(args.voice_dir).expanduser()
    elif os.environ.get("OBSIDIAN_MEM_VOICE_DIR"):
        vdir = Path(os.environ["OBSIDIAN_MEM_VOICE_DIR"]).expanduser()
    else:
        vdir = None
    prefixes = tuple(p.strip() for p in args.prefixes.split(",") if p.strip())
    res = ingest_transcript_directory(
        store,
        tdir,
        prefixes=prefixes,
        voice_dir=vdir,
        min_age_seconds=args.min_age,
        force=args.force,
        dry_run=args.dry_run,
    )
    _emit(res, as_json=True)
    return 0 if not res["errors"] else 1


def cmd_drafts(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    items = store.list_drafts(include_processed=args.include_processed)
    if args.json:
        _emit({"drafts": items, "count": len(items)}, as_json=True)
    elif not items:
        print("No voice drafts found.")
    else:
        for d in items:
            print(f"- {d['draft_id']} [{d['status']}/{d['kind']}] {d['audio_file']} ({d['duration_sec']}s)")
    return 0


def cmd_promote_draft(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.promote_draft(
        args.draft_id,
        project_id=args.project_id,
        summary=args.summary,
        current_state=args.current_state,
        device_state=args.device_state,
        decisions=args.decision or None,
        next_steps=args.next_step or None,
        title=args.title,
        tier=args.tier,
        agent=args.agent,
    )
    _emit(res, as_json=True)
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    res = store.archive(args.identifier, reason=args.reason, agent=args.agent)
    _emit(res, as_json=True)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    store = MemoryStore(vault_path=args.vault, memory_subdir=args.memory_dir)
    report = store.doctor(include_archive=args.include_archive)
    report["detected_agents"] = detect_agents()
    report["version"] = __version__
    _emit(report, as_json=True)
    return 0 if report["ok"] else 1


def cmd_mcp(args: argparse.Namespace) -> int:
    return serve_stdio(vault_path=args.vault, memory_subdir=args.memory_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="obsidian-mem", description=f"{APP_NAME} v{__version__}")
    parser.add_argument("--vault", help="Path to Obsidian vault root.")
    parser.add_argument("--memory-dir", help="Relative subfolder inside vault (e.g. AI_Memory or Atlas/AI_Memory).")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize memory folder layout in an Obsidian vault.")
    p_init.set_defaults(func=cmd_init)

    p_dev = sub.add_parser("device", help="View or configure this host's hardware-bound device identity.")
    p_dev.add_argument("--set-id", help="Set canonical device slug (e.g. laptop-work, home-server).")
    p_dev.add_argument("--set-role", help="Set device role (e.g. workstation-daily, homelab-server-24x7).")
    p_dev.set_defaults(func=cmd_device)

    p_install = sub.add_parser("install", help="Install rules, skills, CLI shim, and MCP config across agents.")
    p_install.add_argument("--agents", default="auto", help="auto | all | comma-separated agent names.")
    p_install.add_argument("--device-id", help="Optional device_id to stamp in local config.")
    p_install.add_argument("--device-role", help="Optional device_role to stamp in local config.")
    p_install.add_argument("--init-vault", action="store_true", help="Initialize starter files if missing.")
    p_install.add_argument("--no-mcp", action="store_true", help="Skip MCP server registration.")
    p_install.add_argument("--no-cli-shim", action="store_true", help="Skip ~/.local/bin/obsidian-mem shim.")
    p_install.add_argument("--custom-agent", help="Custom agent name for future/unsupported tools.")
    p_install.add_argument("--custom-rules", help="Rules markdown path for --custom-agent.")
    p_install.add_argument("--custom-skills", help="Skills directory path for --custom-agent.")
    p_install.add_argument("--custom-mcp-json", help="MCP JSON config path for --custom-agent.")
    p_install.add_argument("--custom-mcp-key", default="mcpServers", help="Top-level key in custom MCP JSON.")
    p_install.set_defaults(func=cmd_install)

    p_un = sub.add_parser("uninstall", help="Remove managed blocks, installed skills, and MCP entries.")
    p_un.add_argument("--agents", default="auto", help="auto | all | comma-separated agent names.")
    p_un.set_defaults(func=cmd_uninstall)

    p_status = sub.add_parser("status", help="Show vault, device identity, sync conflicts, and detected agents.")
    p_status.set_defaults(func=cmd_status)

    p_router = sub.add_parser("router", help="Print (or rebuild) 00_MEMORY_ROUTER.md.")
    p_router.add_argument("--rebuild", action="store_true", help="Regenerate router from YAML frontmatter + events.")
    p_router.add_argument("--with-context", action="store_true", help="Prepend [RUNTIME CONTEXT] grounding header.")
    p_router.set_defaults(func=cmd_router)

    p_search = sub.add_parser("search", help="Search active memory zones with zone-separated SQLite FTS5.")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=8)
    p_search.add_argument("--include-archive", action="store_true")
    p_search.add_argument("--include-history", action="store_true", help="Also search Session History & superseded decisions.")
    p_search.add_argument("--device", help="Filter device_state hits to a specific device_id.")
    p_search.set_defaults(func=cmd_search)

    p_read = sub.add_parser("read", help="Read a memory note by id or filename.")
    p_read.add_argument("identifier")
    p_read.add_argument("--json", action="store_true")
    p_read.add_argument("--with-context", action="store_true", help="Prepend [RUNTIME CONTEXT] grounding header.")
    p_read.set_defaults(func=cmd_read)

    p_save = sub.add_parser("save", help="Save/update a memory note via causal single-writer event log.")
    p_save.add_argument("--project-id", required=True)
    p_save.add_argument("--title")
    p_save.add_argument("--summary", required=True)
    p_save.add_argument("--agent", default="cli")
    p_save.add_argument("--current-state", help="Global truth snapshot (omitting preserves previous global state).")
    p_save.add_argument("--device-state", help="Local state snapshot scoped strictly to this host.")
    p_save.add_argument("--fact-type", choices=["decision", "state", "telemetry"], default="state")
    p_save.add_argument("--source", choices=["user", "tool", "external", "web"], default="tool", help="Trust tier for this memory update.")
    p_save.add_argument("--decision", action="append", default=[])
    p_save.add_argument("--supersedes", action="append", default=[])
    p_save.add_argument("--next-step", action="append", default=[])
    p_save.add_argument("--completed-step", action="append", default=[])
    p_save.add_argument("--file", action="append", default=[])
    p_save.add_argument("--status", default="active")
    p_save.add_argument("--tier", choices=["profile", "episodic", "semantic", "procedural"], default="episodic")
    p_save.add_argument("--tag", action="append", default=[])
    p_save.add_argument("--base-event-id", help="Optional causal head observed during read (stale-read guard).")
    p_save.set_defaults(func=cmd_save)

    p_res = sub.add_parser("resolve", help="Resolve N-way concurrent multi-device conflict branches.")
    p_res.add_argument("project_id")
    p_res.add_argument("--current-state", required=True)
    p_res.add_argument("--summary")
    p_res.add_argument("--decision", action="append", default=[])
    p_res.add_argument("--supersedes", action="append", default=[])
    p_res.add_argument("--next-step", action="append", default=[])
    p_res.add_argument("--completed-step", action="append", default=[])
    p_res.add_argument("--status", default="active")
    p_res.add_argument("--agent", default="cli")
    p_res.set_defaults(func=cmd_resolve)

    p_rec = sub.add_parser("reconcile", help="Reconcile peer event streams, human edits, and conflict files.")
    p_rec.set_defaults(func=cmd_reconcile)

    p_mig = sub.add_parser("migrate", help="Non-destructively wrap legacy notes and emit GENESIS events.")
    p_mig.add_argument("--dry-run", action="store_true")
    p_mig.set_defaults(func=cmd_migrate)

    p_cmp = sub.add_parser("compact", help="Compact old JSONL shards owned by THIS device into archive/*.jsonl.gz.")
    p_cmp.add_argument("--older-than-months", type=int, default=12)
    p_cmp.add_argument("--dry-run", action="store_true")
    p_cmp.set_defaults(func=cmd_compact)

    p_srv = sub.add_parser("serve-http", help="Run zero-dependency HTTP/MCP/OpenAPI 3.1 gateway with CIDR guard & dual-scope auth.")
    p_srv.add_argument("--host", default="0.0.0.0")
    p_srv.add_argument("--port", type=int, default=8787)
    p_srv.add_argument("--allow-cidr", action="append", default=[], help="Allowed client CIDR (defaults to loopback + Tailscale + private Docker).")
    p_srv.add_argument("--allow-http-archive", action="store_true", help="Allow memory_archive over HTTP (disabled by default).")
    p_srv.add_argument("--insecure-no-auth", action="store_true", help="Disable Bearer token requirement (testing only).")
    p_srv.add_argument("--voice-dir", help="Audio inbox directory for /v1/voice/upload (defaults to <vault>/Rekaman_Suara).")
    p_srv.set_defaults(func=cmd_serve_http)

    p_iv = sub.add_parser("ingest-voice", help="Transcribe matching audio recordings (or a slice) into isolated _drafts/ notes.")
    p_iv.add_argument("--voice-dir", help="Audio inbox directory (defaults to <vault>/Rekaman_Suara).")
    p_iv.add_argument("--file", help="Single audio file to transcribe (bypasses prefix filter).")
    p_iv.add_argument("--start-sec", help="Optional slice start (seconds, MM:SS, or HH:MM:SS) for --file.")
    p_iv.add_argument("--end-sec", help="Optional slice end (seconds, MM:SS, or HH:MM:SS) for --file.")
    p_iv.add_argument("--attach-to-draft", help="Append --file transcript complement onto an existing draft_id.")
    p_iv.add_argument("--prefixes", default="mem-,meet-", help="Comma-separated allowed filename prefixes.")
    p_iv.add_argument("--backend", choices=["whisper-cpp", "openai-api"], default="whisper-cpp")
    p_iv.add_argument("--whisper-bin", help="Path to whisper-cli binary.")
    p_iv.add_argument("--whisper-model", help="Path to GGML Whisper model file.")
    p_iv.add_argument("--vad-model", help="Path to GGML Silero VAD model file.")
    p_iv.add_argument("--api-url", help="OpenAI-compatible /v1/audio/transcriptions URL.")
    p_iv.add_argument("--api-model", default="whisper-1")
    p_iv.add_argument("--language", default="id")
    p_iv.add_argument("--threads", type=int, default=6)
    p_iv.add_argument("--chunk-minutes", type=int, default=10)
    p_iv.add_argument("--min-age", type=float, default=5.0)
    p_iv.add_argument("--summarize-ollama-url", help="Optional Ollama base URL for opt-in draft analysis.")
    p_iv.add_argument("--summarize-ollama-model", help="Optional Ollama model name (keep_alive=0).")
    p_iv.add_argument("--force", action="store_true", help="Re-transcribe even if SHA-256 already processed.")
    p_iv.add_argument("--dry-run", action="store_true")
    p_iv.set_defaults(func=cmd_ingest_voice)

    p_it = sub.add_parser("ingest-transcript", help="Ingest Tactiq or plain-text meeting transcripts (.txt/.md) into _drafts/.")
    p_it.add_argument("--transcript-dir", help="Transcript inbox directory (defaults to OBSIDIAN_MEM_TRANSCRIPT_DIR or <vault>/Transkrip).")
    p_it.add_argument("--voice-dir", help="Optional audio directory for complementary recording gap detection.")
    p_it.add_argument("--prefixes", default="", help="Optional comma-separated allowed filename prefixes.")
    p_it.add_argument("--min-age", type=float, default=5.0)
    p_it.add_argument("--force", action="store_true", help="Re-ingest even if SHA-256 already processed.")
    p_it.add_argument("--dry-run", action="store_true")
    p_it.set_defaults(func=cmd_ingest_transcript)

    p_dr = sub.add_parser("drafts", help="List isolated voice drafts pending review.")
    p_dr.add_argument("--include-processed", action="store_true")
    p_dr.add_argument("--json", action="store_true")
    p_dr.set_defaults(func=cmd_drafts)

    p_pd = sub.add_parser("promote-draft", help="Promote a reviewed voice draft into active memory (source=user).")
    p_pd.add_argument("draft_id")
    p_pd.add_argument("--project-id", required=True)
    p_pd.add_argument("--summary")
    p_pd.add_argument("--current-state")
    p_pd.add_argument("--device-state")
    p_pd.add_argument("--decision", action="append", default=[])
    p_pd.add_argument("--next-step", action="append", default=[])
    p_pd.add_argument("--title")
    p_pd.add_argument("--tier", choices=["profile", "episodic", "semantic", "procedural"], default="episodic")
    p_pd.add_argument("--agent", default="voice-promote")
    p_pd.set_defaults(func=cmd_promote_draft)

    p_arch = sub.add_parser("archive", help="Archive a note into 05_Archive/ via causal event.")
    p_arch.add_argument("identifier")
    p_arch.add_argument("--reason", default="completed")
    p_arch.add_argument("--agent", default="cli")
    p_arch.set_defaults(func=cmd_archive)

    p_doc = sub.add_parser("doctor", help="Validate vault health, conflicts, JSONL integrity, wikilinks, and paths.")
    p_doc.add_argument("--include-archive", action="store_true", help="Also audit wikilinks inside 05_Archive/.")
    p_doc.set_defaults(func=cmd_doctor)

    p_mcp = sub.add_parser("mcp", help="Run the zero-dependency MCP server over stdio.")
    p_mcp.set_defaults(func=cmd_mcp)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

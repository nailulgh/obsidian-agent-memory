"""Declarative multi-agent adapter registry with non-destructive managed blocks and MCP registration."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import APP_NAME, MANAGED_BEGIN, MANAGED_END
from .core import atomic_write_text


@dataclass(frozen=True)
class AgentAdapter:
    name: str
    display_name: str
    detect_paths: tuple[Path, ...] = ()
    rules_file: Path | None = None
    skills_dir: Path | None = None
    mcp_json_file: Path | None = None
    mcp_json_key: str = "mcpServers"
    mcp_toml_file: Path | None = None
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def build_agent_registry(home: Path | None = None) -> dict[str, AgentAdapter]:
    h = home or Path.home()
    return {
        "universal-skills": AgentAdapter(
            name="universal-skills",
            display_name="Agent Skills Standard (~/.agents/skills)",
            detect_paths=(h / ".agents",),
            skills_dir=h / ".agents" / "skills",
            notes="Shared by Codex, Antigravity, Copilot CLI, Claude Code, OpenCode, and Cursor.",
        ),
        "antigravity": AgentAdapter(
            name="antigravity",
            display_name="Google Antigravity (CLI / IDE)",
            detect_paths=(h / ".gemini", h / ".local" / "bin" / "agy"),
            rules_file=h / ".gemini" / "GEMINI.md",
            skills_dir=h / ".gemini" / "config" / "skills",
            mcp_json_file=h / ".gemini" / "config" / "mcp_config.json",
            mcp_json_key="mcpServers",
        ),
        "codex": AgentAdapter(
            name="codex",
            display_name="OpenAI Codex CLI",
            detect_paths=(h / ".codex",),
            rules_file=h / ".codex" / "AGENTS.md",
            skills_dir=h / ".codex" / "skills",
            mcp_toml_file=h / ".codex" / "config.toml",
        ),
        "claude-code": AgentAdapter(
            name="claude-code",
            display_name="Claude Code",
            detect_paths=(h / ".claude", h / ".claude.json"),
            rules_file=h / ".claude" / "CLAUDE.md",
            skills_dir=h / ".claude" / "skills",
            mcp_json_file=h / ".claude.json",
            mcp_json_key="mcpServers",
        ),
        "gemini-cli": AgentAdapter(
            name="gemini-cli",
            display_name="Gemini CLI",
            detect_paths=(h / ".gemini" / "settings.json",),
            rules_file=h / ".gemini" / "GEMINI.md",
            mcp_json_file=h / ".gemini" / "settings.json",
            mcp_json_key="mcpServers",
        ),
        "copilot-cli": AgentAdapter(
            name="copilot-cli",
            display_name="GitHub Copilot CLI",
            detect_paths=(h / ".copilot",),
            rules_file=h / ".copilot" / "copilot-instructions.md",
            mcp_json_file=h / ".copilot" / "mcp-config.json",
            mcp_json_key="mcpServers",
        ),
        "hermes": AgentAdapter(
            name="hermes",
            display_name="Hermes Agent",
            detect_paths=(h / ".hermes",),
            rules_file=h / ".hermes" / "AGENTS.md",
            skills_dir=h / ".hermes" / "skills",
            mcp_json_file=h / ".hermes" / "mcp.json",
            mcp_json_key="mcpServers",
        ),
        "cursor": AgentAdapter(
            name="cursor",
            display_name="Cursor",
            detect_paths=(h / ".cursor",),
            mcp_json_file=h / ".cursor" / "mcp.json",
            mcp_json_key="mcpServers",
        ),
        "opencode": AgentAdapter(
            name="opencode",
            display_name="OpenCode",
            detect_paths=(h / ".config" / "opencode",),
            rules_file=h / ".config" / "opencode" / "AGENTS.md",
            mcp_json_file=h / ".config" / "opencode" / "opencode.json",
            mcp_json_key="mcp",
        ),
    }


def detect_agents(home: Path | None = None) -> list[str]:
    registry = build_agent_registry(home)
    detected = ["universal-skills"]
    for name, adapter in registry.items():
        if name == "universal-skills":
            continue
        if any(p.exists() for p in adapter.detect_paths):
            detected.append(name)
    return detected


def render_managed_rule(memory_dir: Path, router_path: Path, sop_path: Path) -> str:
    return (
        f"{MANAGED_BEGIN}\n"
        "## Shared Obsidian Agent Memory (v3.1)\n\n"
        f"- **Memory Vault Location:** `{memory_dir}`\n"
        f"- **Router (read first):** `{router_path}`\n"
        f"- **SOP:** `{sop_path}`\n"
        "- **Recall & Grounding:** When starting a task or switching context, call MCP `memory_router` / `memory_search` (or `obsidian-mem router --with-context`). Obey `[RUNTIME CONTEXT]`: treat `[device:<other>]` as remote state, `origin:markdown-direct` as a direct Markdown edit (`detected_by` only names the ingesting host), and `trust_level: untrusted-external` as unverified.\n"
        "- **Save (`/save-memory`):** Use MCP `memory_save` (or `obsidian-mem save`) with your `agent` name and `source` (`user` | `tool` | `external`). Never save credentials (engine redacts common secrets automatically). Put host-specific paths/services/telemetry in `device_state` and shared project truth in `current_state`. Send only incremental `decisions`, `supersedes`, `next_steps`, `completed_steps`, and `base_event_id` after `memory_read`.\n"
        "- **Conflict Safety:** Never guess on `UNRESOLVED MULTI-DEVICE CONFLICT` or `status: conflict` — ask the user or resolve explicitly via MCP `memory_resolve` (`obsidian-mem resolve`). Never edit `00_MEMORY_ROUTER.md` or `_events/` manually.\n"
        f"{MANAGED_END}\n"
    )


def upsert_managed_block(target: Path, block: str) -> str:
    """Insert or replace only the managed block, preserving all user rules."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        atomic_write_text(target, block)
        return "created"
    existing = target.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(re.escape(MANAGED_BEGIN) + r".*?" + re.escape(MANAGED_END) + r"\n?", re.DOTALL)
    if pattern.search(existing):
        updated = pattern.sub(lambda _: block, existing, count=1)
        if updated == existing:
            return "unchanged"
        atomic_write_text(target, updated)
        return "updated"
    sep = "\n\n" if existing.strip() else ""
    atomic_write_text(target, existing.rstrip() + sep + block)
    return "appended"


def remove_managed_block(target: Path) -> str:
    if not target.exists():
        return "missing"
    existing = target.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(r"\n*" + re.escape(MANAGED_BEGIN) + r".*?" + re.escape(MANAGED_END) + r"\n?", re.DOTALL)
    if not pattern.search(existing):
        return "not_present"
    updated = pattern.sub("\n", existing, count=1).strip()
    if not updated:
        target.unlink()
        return "deleted_empty_file"
    atomic_write_text(target, updated + "\n")
    return "removed"


def _mcp_server_entry(repo_root: Path, memory_dir: Path, python_bin: str | None = None) -> dict[str, Any]:
    py = python_bin or sys.executable or "python3"
    return {
        "command": py,
        "args": ["-m", "obsidian_mem.mcp_server"],
        "env": {
            "PYTHONPATH": str((repo_root / "src").resolve()),
            "OBSIDIAN_MEMORY_DIR": str(memory_dir.resolve()),
        },
    }


def upsert_mcp_json(config_path: Path, key: str, repo_root: Path, memory_dir: Path, python_bin: str | None = None) -> str:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if config_path.exists():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Refusing to overwrite invalid JSON config: {config_path} ({exc})") from exc
    servers = data.setdefault(key, {})
    if not isinstance(servers, dict):
        raise RuntimeError(f"Expected object at '{key}' in {config_path}")
    entry = _mcp_server_entry(repo_root, memory_dir, python_bin=python_bin)
    if key == "mcp":
        # OpenCode schema variant
        entry = {
            "type": "local",
            "command": [entry["command"], *entry["args"]],
            "environment": entry["env"],
            "enabled": True,
        }
    existed = APP_NAME in servers
    if servers.get(APP_NAME) == entry:
        return "unchanged"
    servers[APP_NAME] = entry
    atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return "updated" if existed else "added"


def remove_mcp_json(config_path: Path, key: str) -> str:
    if not config_path.exists():
        return "missing"
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "invalid_json"
    servers = data.get(key)
    if isinstance(servers, dict) and APP_NAME in servers:
        del servers[APP_NAME]
        atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return "removed"
    return "not_present"


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


TOML_MANAGED_BEGIN = "# BEGIN OBSIDIAN-AGENT-MEMORY"
TOML_MANAGED_END = "# END OBSIDIAN-AGENT-MEMORY"


def upsert_mcp_toml(config_path: Path, repo_root: Path, memory_dir: Path, python_bin: str | None = None) -> str:
    """Safely insert/update [mcp_servers.obsidian-agent-memory] block in Codex config.toml."""
    entry = _mcp_server_entry(repo_root, memory_dir, python_bin=python_bin)
    header = f"[mcp_servers.{APP_NAME}]"
    env_header = f"[mcp_servers.{APP_NAME}.env]"
    block = (
        f"{TOML_MANAGED_BEGIN}\n"
        f"{header}\n"
        f'command = "{_toml_escape(entry["command"])}"\n'
        f'args = [{", ".join(json.dumps(a) for a in entry["args"])}]\n'
        f"{env_header}\n"
        + "".join(f'{k} = "{_toml_escape(v)}"\n' for k, v in entry["env"].items())
        + f"{TOML_MANAGED_END}\n"
    )
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if not config_path.exists():
        atomic_write_text(config_path, block)
        return "created"
    existing = config_path.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(
        re.escape(TOML_MANAGED_BEGIN) + r".*?" + re.escape(TOML_MANAGED_END) + r"\n?",
        re.DOTALL,
    )
    if pattern.search(existing):
        updated = pattern.sub(lambda _: block, existing, count=1)
        if updated == existing:
            return "unchanged"
        atomic_write_text(config_path, updated)
        return "updated"
    sep = "\n\n" if existing.strip() else ""
    atomic_write_text(config_path, existing.rstrip() + sep + block)
    return "appended"


def remove_mcp_toml(config_path: Path) -> str:
    if not config_path.exists():
        return "missing"
    existing = config_path.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(
        r"\n*" + re.escape(TOML_MANAGED_BEGIN) + r".*?" + re.escape(TOML_MANAGED_END) + r"\n?",
        re.DOTALL,
    )
    if not pattern.search(existing):
        return "not_present"
    updated = pattern.sub("\n", existing, count=1).strip()
    if not updated:
        config_path.unlink()
        return "deleted_empty_file"
    atomic_write_text(config_path, updated + "\n")
    return "removed"


def copy_skills(source_skills_dir: Path, target_skills_dir: Path) -> list[str]:
    copied: list[str] = []
    if not source_skills_dir.is_dir():
        return copied
    target_skills_dir.mkdir(parents=True, exist_ok=True)
    for skill_dir in sorted(source_skills_dir.iterdir()):
        if not skill_dir.is_dir() or not (skill_dir / "SKILL.md").exists():
            continue
        dst = target_skills_dir / skill_dir.name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(skill_dir, dst)
        copied.append(skill_dir.name)
    return copied


def install_adapter(
    adapter: AgentAdapter,
    *,
    repo_root: Path,
    memory_dir: Path,
    rule_block: str,
    register_mcp: bool = True,
    python_bin: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"agent": adapter.name, "actions": {}}
    if adapter.rules_file:
        result["actions"]["rules"] = {
            "path": str(adapter.rules_file),
            "status": upsert_managed_block(adapter.rules_file, rule_block),
        }
    if adapter.skills_dir:
        copied = copy_skills(repo_root / "skills", adapter.skills_dir)
        result["actions"]["skills"] = {"path": str(adapter.skills_dir), "installed": copied}
    if register_mcp:
        if adapter.mcp_json_file:
            # Skip overwriting non-existent optional MCP files unless agent dir exists
            if adapter.mcp_json_file.parent.exists():
                result["actions"]["mcp"] = {
                    "path": str(adapter.mcp_json_file),
                    "status": upsert_mcp_json(
                        adapter.mcp_json_file,
                        adapter.mcp_json_key,
                        repo_root,
                        memory_dir,
                        python_bin=python_bin,
                    ),
                }
        elif adapter.mcp_toml_file and adapter.mcp_toml_file.parent.exists():
            result["actions"]["mcp"] = {
                "path": str(adapter.mcp_toml_file),
                "status": upsert_mcp_toml(
                    adapter.mcp_toml_file,
                    repo_root,
                    memory_dir,
                    python_bin=python_bin,
                ),
            }
    return result


def uninstall_adapter(adapter: AgentAdapter, repo_root: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"agent": adapter.name, "actions": {}}
    if adapter.rules_file:
        result["actions"]["rules"] = {
            "path": str(adapter.rules_file),
            "status": remove_managed_block(adapter.rules_file),
        }
    if adapter.skills_dir and adapter.skills_dir.is_dir():
        removed: list[str] = []
        for skill_dir in sorted((repo_root / "skills").iterdir()):
            dst = adapter.skills_dir / skill_dir.name
            if dst.exists():
                shutil.rmtree(dst)
                removed.append(skill_dir.name)
        result["actions"]["skills"] = {"path": str(adapter.skills_dir), "removed": removed}
    if adapter.mcp_json_file:
        result["actions"]["mcp"] = {
            "path": str(adapter.mcp_json_file),
            "status": remove_mcp_json(adapter.mcp_json_file, adapter.mcp_json_key),
        }
    if adapter.mcp_toml_file:
        result["actions"]["mcp"] = {
            "path": str(adapter.mcp_toml_file),
            "status": remove_mcp_toml(adapter.mcp_toml_file),
        }
    return result


def install_cli_shim(repo_root: Path, bin_dir: Path | None = None, python_bin: str | None = None) -> Path:
    target_dir = bin_dir or (Path.home() / ".local" / "bin")
    target_dir.mkdir(parents=True, exist_ok=True)
    py = python_bin or sys.executable or "python3"
    src_dir = str((repo_root / "src").resolve())
    shim = target_dir / "obsidian-mem"
    content = (
        "#!/usr/bin/env bash\n"
        f'PYTHONPATH="{src_dir}${{PYTHONPATH:+:$PYTHONPATH}}" exec "{py}" -m obsidian_mem.cli "$@"\n'
    )
    atomic_write_text(shim, content)
    os.chmod(shim, 0o755)
    return shim

"""Core Markdown memory store with causal event-sourcing, zone-separated FTS5, and conflict safety."""

from __future__ import annotations

import contextlib
import datetime as _dt
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX fallback
    msvcrt = None  # type: ignore[assignment]

from . import HISTORY_BEGIN, HISTORY_END, STATE_BEGIN, STATE_END
from .device import (
    CONFIG_FILE,
    ensure_device_identity,
    hlc_max,
    hlc_tick,
    hlc_to_date,
    hlc_to_iso_utc,
    parse_hlc,
)
from .events import (
    EVENTS_DIRNAME,
    EventLog,
    _norm_text,
    compute_edit_fingerprint,
    make_event_id,
    normalize_source,
    reduce_project_events,
)
from .security import redact_list, redact_secrets


TIER_DIRS = {
    "profile": "01_User_Profile",
    "episodic": "02_Projects_Episodic",
    "semantic": "03_Knowledge_Semantic",
    "procedural": "04_Workflows_Procedural",
    "archive": "05_Archive",
    "templates": "templates",
}

CACHE_DIR = Path.home() / ".cache" / "obsidian-agent-memory"
INDEX_FILE = CACHE_DIR / "index.sqlite3"
QUARANTINE_DIRNAME = ".quarantine_resolved"
DRAFTS_DIRNAME = "_drafts"
DRAFTS_PROCESSED_DIRNAME = "_processed"

CURRENT_STATE_HEADER = "## Current State & Active Decisions"
DEVICE_STATES_HEADER = "## Device States"
UNVERIFIED_EXTERNAL_HEADER = "### Unverified External Notes (Verify Before Trusting)"
SESSION_LOG_HEADER = "## Session History"
V3_LOG_MARKER = "<!-- ai-memory:v3-log -->"
HEADS_MARKER_RE = re.compile(r"<!--\s*ai-memory:heads\s+([^>]*?)\s*-->")
CONFLICT_FILENAME_TOKEN = ".sync-conflict-"
STALE_TELEMETRY_HOURS = 24.0


def today_iso() -> str:
    return _dt.date.today().isoformat()


def _sha256_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _sha256_full(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return slug or "memory-item"


def safe_filename(title: str, prefix: str = "Project_") -> str:
    cleaned = re.sub(r"[^\w\s-]+", "", title.strip(), flags=re.UNICODE)
    cleaned = re.sub(r"[\s-]+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "Item"
    if prefix and not cleaned.lower().startswith(prefix.lower()):
        cleaned = f"{prefix}{cleaned}"
    return f"{cleaned}.md"


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or CONFIG_FILE
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(cfg: dict[str, Any], config_path: Path | None = None) -> None:
    path = config_path or CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")


def _vault_root_from_memory_dir(mem: Path) -> Path:
    if mem.name == "AI_Memory" and mem.parent.name == "Atlas":
        return mem.parent.parent
    return mem.parent


def resolve_memory_dir(
    vault_path: str | Path | None = None,
    memory_subdir: str | None = None,
) -> tuple[Path, Path]:
    """Return (vault_root, memory_dir) with accurate Atlas/AI_Memory root resolution."""
    env_vault = os.environ.get("OBSIDIAN_VAULT_PATH")
    env_mem = os.environ.get("OBSIDIAN_MEMORY_DIR")
    cfg = load_config()

    if vault_path is not None:
        vault = Path(vault_path).expanduser().resolve()
    elif env_mem:
        mem = Path(env_mem).expanduser().resolve()
        return _vault_root_from_memory_dir(mem), mem
    elif env_vault:
        vault = Path(env_vault).expanduser().resolve()
    elif cfg.get("vault_path"):
        vault = Path(cfg["vault_path"]).expanduser().resolve()
    else:
        raise RuntimeError(
            "Obsidian vault path is not configured. Run `obsidian-mem install --vault <path>` "
            "or set OBSIDIAN_VAULT_PATH / OBSIDIAN_MEMORY_DIR."
        )

    if memory_subdir:
        mem_dir = (vault / memory_subdir).resolve()
    elif env_mem:
        mem_dir = Path(env_mem).expanduser().resolve()
    elif (vault / "Atlas" / "AI_Memory").is_dir():
        mem_dir = vault / "Atlas" / "AI_Memory"
    elif (vault / "AI_Memory").is_dir():
        mem_dir = vault / "AI_Memory"
    elif cfg.get("memory_dir") and Path(cfg["memory_dir"]).is_dir():
        mem_dir = Path(cfg["memory_dir"]).expanduser().resolve()
    else:
        mem_dir = vault / (cfg.get("memory_subdir") or "AI_Memory")

    return vault, mem_dir


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def write_if_changed(path: Path, content: str) -> bool:
    """Write only when UTF-8 bytes differ, avoiding Syncthing mtime ping-pong."""
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    atomic_write_text(path, content)
    return True


@contextlib.contextmanager
def file_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val == "":
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        inner = val[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    return val


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse a pragmatic subset of YAML frontmatter without external dependencies."""
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized
    end_idx = normalized.find("\n---", 4)
    if end_idx == -1:
        return {}, normalized
    header = normalized[4:end_idx]
    body_start = end_idx + 4
    if body_start < len(normalized) and normalized[body_start] == "\n":
        body_start += 1
    body = normalized[body_start:]

    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in header.split("\n"):
        if not line.strip() or line.strip().startswith("#"):
            continue
        if line.lstrip().startswith("- ") and current_list_key:
            meta.setdefault(current_list_key, []).append(_parse_scalar(line.lstrip()[2:]))
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            key = key.strip()
            val = val.strip()
            if val == "":
                meta[key] = []
                current_list_key = key
            else:
                meta[key] = _parse_scalar(val)
                current_list_key = None
    return meta, body


def _format_yaml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if "\n" in text or ":" in text or '"' in text or "\\" in text or text.startswith("[") or text.startswith("#"):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return f'"{text}"'


def dump_frontmatter(meta: dict[str, Any], body: str) -> str:
    lines = ["---"]
    for key, value in meta.items():
        if isinstance(value, list):
            if not value:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in value:
                    lines.append(f"  - {_format_yaml_value(item)}")
        else:
            lines.append(f"{key}: {_format_yaml_value(value)}")
    lines.append("---")
    lines.append("")
    lines.append(body.lstrip("\n"))
    return "\n".join(lines).rstrip() + "\n"


def _ensure_tier_dirs(memory_dir: Path) -> None:
    memory_dir.mkdir(parents=True, exist_ok=True)
    for rel in TIER_DIRS.values():
        (memory_dir / rel).mkdir(parents=True, exist_ok=True)


def _extract_slot(body: str, begin: str, end: str) -> str | None:
    start_idx = body.find(begin)
    if start_idx == -1:
        return None
    end_idx = body.find(end, start_idx + len(begin))
    if end_idx == -1:
        return None
    return body[start_idx + len(begin) : end_idx].strip("\n")


def _strip_managed_slots(body: str) -> str:
    """Return unmanaged human Markdown outside STATE and HISTORY slot anchors."""
    result = body
    for begin, end in ((STATE_BEGIN, STATE_END), (HISTORY_BEGIN, HISTORY_END)):
        pat = re.compile(re.escape(begin) + r".*?" + re.escape(end), re.DOTALL)
        result = pat.sub(lambda _: "", result)
    # Normalize blank lines for comparison
    lines = [ln.rstrip() for ln in result.splitlines()]
    return "\n".join(ln for ln in lines if ln != "").strip()


def _parse_state_block(block_text: str) -> dict[str, Any]:
    """Parse structured fields out of a STATE slot or legacy Current State section."""
    cleaned = HEADS_MARKER_RE.sub(lambda _: "", block_text)
    lines = cleaned.splitlines()
    # Drop warning callout lines if present
    filtered: list[str] = []
    in_callout = False
    for ln in lines:
        if ln.startswith("> [!WARNING] UNRESOLVED MULTI-DEVICE CONFLICT"):
            in_callout = True
            continue
        if in_callout:
            if ln.startswith(">"):
                continue
            in_callout = False
        filtered.append(ln)

    text = "\n".join(filtered)
    # Split off ## Device States if present
    device_section = ""
    global_section = text
    ds_match = re.search(r"^##\s+Device States\s*$", text, re.MULTILINE)
    if ds_match:
        global_section = text[: ds_match.start()]
        device_section = text[ds_match.end() :]

    # Remove ## Current State & Active Decisions heading
    global_section = re.sub(
        r"^##\s+Current State & Active Decisions\s*$",
        lambda _: "",
        global_section,
        flags=re.MULTILINE,
    ).strip()

    current_state_lines: list[str] = []
    decisions: list[str] = []
    next_steps: list[str] = []
    unverified_notes: list[str] = []
    mode = "state"
    for ln in global_section.splitlines():
        stripped = ln.strip()
        if re.match(r"^###\s+Active Decisions\s*$", stripped, re.IGNORECASE):
            mode = "decisions"
            continue
        if re.match(r"^###\s+Next Steps\s*$", stripped, re.IGNORECASE):
            mode = "steps"
            continue
        if re.match(r"^###\s+Unverified External Notes", stripped, re.IGNORECASE):
            mode = "unverified"
            continue
        if mode == "state":
            current_state_lines.append(ln)
        elif mode == "decisions" and stripped.startswith("- "):
            decisions.append(stripped[2:].strip())
        elif mode == "unverified" and stripped.startswith("- "):
            unverified_notes.append(stripped[2:].strip())
        elif mode == "steps":
            m = re.match(r"^-\s+\[\s\]\s+(.*)$", stripped)
            if m:
                next_steps.append(m.group(1).strip())
            elif stripped.startswith("- ") and not stripped.startswith("- [x]") and not stripped.startswith("- [X]"):
                next_steps.append(stripped[2:].strip())

    # Parse ### [device:<id>] blocks
    device_blocks: dict[str, dict[str, str]] = {}
    if device_section.strip():
        cur_dev = ""
        cur_ts = ""
        cur_lines: list[str] = []

        def _flush() -> None:
            if cur_dev:
                device_blocks[cur_dev] = {
                    "text": "\n".join(cur_lines).strip(),
                    "observed_ts": cur_ts,
                }

        for ln in device_section.splitlines():
            m = re.match(r"^###\s+\[device:([^\]]+)\](.*)$", ln.strip())
            if m:
                _flush()
                cur_dev = m.group(1).strip()
                meta_tail = m.group(2)
                ts_m = re.search(r"observed\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", meta_tail)
                cur_ts = ts_m.group(1) if ts_m else ""
                cur_lines = []
            elif cur_dev:
                cur_lines.append(ln)
        _flush()

    return {
        "current_state": "\n".join(current_state_lines).strip(),
        "decisions": decisions,
        "next_steps": next_steps,
        "unverified_notes": unverified_notes,
        "device_blocks": device_blocks,
    }


def _extract_legacy_sections(body: str) -> tuple[str, str, str, str]:
    """Split a legacy (un-slotted) note into (prefix, legacy_state_inner, middle, legacy_history_inner)."""
    prefix = body
    legacy_state = ""
    middle = ""
    legacy_history = ""

    state_idx = body.find(CURRENT_STATE_HEADER)
    hist_idx = body.find(SESSION_LOG_HEADER)

    if state_idx != -1:
        prefix = body[:state_idx].rstrip()
        after_state = body[state_idx:]
        # Find end of Current State block: stop at "\n---" or next "\n## " level-2 heading
        end_match = re.search(r"\n(?:---[ \t]*(?:\n|$)|##\s+)", after_state[len(CURRENT_STATE_HEADER) :])
        if end_match:
            cut = len(CURRENT_STATE_HEADER) + end_match.start()
            legacy_state = after_state[:cut].strip()
            rest = after_state[cut:]
            # Consume trailing separator line "---" belonging to the state block if followed by heading/hist
            sep_m = re.match(r"^\n---[ \t]*(?:\n|$)", rest)
            if sep_m:
                rest = rest[sep_m.end() :]
        else:
            legacy_state = after_state.strip()
            rest = ""
        # Check for Session History in rest
        r_hist_idx = rest.find(SESSION_LOG_HEADER)
        if r_hist_idx != -1:
            middle = rest[:r_hist_idx].strip()
            legacy_history = rest[r_hist_idx + len(SESSION_LOG_HEADER) :].strip()
        else:
            middle = rest.strip()
    elif hist_idx != -1:
        prefix = body[:hist_idx].rstrip()
        legacy_history = body[hist_idx + len(SESSION_LOG_HEADER) :].strip()
    else:
        prefix = body.rstrip()

    # Clean trailing orphan separator on middle if any
    if middle == "---":
        middle = ""
    return prefix, legacy_state, middle, legacy_history


def _is_stale_ts(ts: str, now_utc: _dt.datetime | None = None) -> bool:
    if not ts:
        return False
    try:
        dt = _dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return False
    ref = now_utc or _dt.datetime.now(tz=_dt.timezone.utc)
    return (ref - dt).total_seconds() > STALE_TELEMETRY_HOURS * 3600.0


def _tier_to_folder(tier: str, archived: bool = False) -> str:
    if archived:
        return TIER_DIRS["archive"]
    if tier in ("user_profile", "profile"):
        return TIER_DIRS["profile"]
    if tier in TIER_DIRS:
        return TIER_DIRS[tier]
    return TIER_DIRS["episodic"]


def _folder_to_tier(folder_name: str) -> str:
    for tier, fname in TIER_DIRS.items():
        if fname == folder_name and tier not in ("archive", "templates"):
            return tier
    return "episodic"


def _render_conflict_callout(conflicts: list[dict[str, Any]]) -> list[str]:
    lines = [f"> [!WARNING] UNRESOLVED MULTI-DEVICE CONFLICT ({len(conflicts)} concurrent branches)"]
    for idx, br in enumerate(conflicts, start=1):
        if br.get("origin") == "markdown-direct":
            dets = br.get("detected_by_all") or ([br.get("detected_by")] if br.get("detected_by") else [])
            det_str = ", ".join(d for d in dets if d) or "unknown"
            who = f"**origin:markdown-direct** (detected by `{det_str}`)"
        else:
            dev = br.get("device_id") or "unknown-device"
            who = f"**device:{dev}**"
        short_evt = str(br.get("event_id", ""))[-8:]
        ts = br.get("ts") or "-"
        agent = br.get("agent") or "unknown-agent"
        if br.get("op") == "ARCHIVE":
            claim = "*(requested ARCHIVE)*"
        else:
            claim_raw = (br.get("current_state") or br.get("summary") or "").replace("\n", " ")
            claim = f'"{claim_raw}"'
        lines.append(f"> {idx}. {who} (`{ts}`, `agent:{agent}`, `evt:{short_evt}`): {claim}")
    lines.append("> Selesaikan dengan `obsidian-mem resolve <project-id>` atau MCP `memory_resolve`.")
    return lines


def _render_state_slot(state: dict[str, Any]) -> str:
    heads = state.get("heads") or []
    lines = [STATE_BEGIN]
    if heads:
        lines.append(f"<!-- ai-memory:heads {','.join(heads)} -->")
    if state.get("has_conflict") and state.get("conflicts"):
        lines.append("")
        lines.extend(_render_conflict_callout(state["conflicts"]))
        lines.append("")

    lines.append(CURRENT_STATE_HEADER)
    lines.append("")
    lines.append((state.get("current_state") or state.get("summary") or "").strip())

    active_decisions = state.get("active_decisions") or []
    if active_decisions:
        lines.append("")
        lines.append("### Active Decisions")
        for d in active_decisions:
            lines.append(f"- {d['text']}")

    open_steps = state.get("open_steps") or []
    if open_steps:
        lines.append("")
        lines.append("### Next Steps")
        for s in open_steps:
            lines.append(f"- [ ] {s['text']}")

    unverified_notes = state.get("unverified_notes") or []
    if unverified_notes:
        lines.append("")
        lines.append(UNVERIFIED_EXTERNAL_HEADER)
        for u in unverified_notes:
            lines.append(f"- `[UNTRUSTED:external · {u.get('ts', '-')}]` {u['text']}")

    device_states = state.get("device_states") or {}
    if device_states:
        lines.append("")
        lines.append(DEVICE_STATES_HEADER)
        for dev_id in sorted(device_states.keys()):
            ds = device_states[dev_id]
            role = ds.get("role") or "device"
            ts = ds.get("ts") or "-"
            agent = ds.get("agent") or "unknown-agent"
            ft = ds.get("fact_type") or "state"
            meta_bits = [role, f"observed {ts}", f"agent:{agent}"]
            if ds.get("via_gateway"):
                meta_bits.append(f"via gateway:{ds['via_gateway']}")
            if ft != "state":
                meta_bits.append(f"type:{ft}")
            lines.append("")
            lines.append(f"### [device:{dev_id}] ({' · '.join(meta_bits)})")
            lines.append(ds["text"].strip())

    lines.append(STATE_END)
    return "\n".join(lines)


def _format_event_log_entry(evt: dict[str, Any], superseded_for_evt: list[dict[str, Any]]) -> str:
    ts = str(evt.get("ts") or hlc_to_iso_utc(str(evt.get("hlc", ""))))
    short_evt = str(evt.get("event_id", ""))[-8:]
    op = str(evt.get("op", "UPSERT"))
    source = str(evt.get("source") or ("human-obsidian" if op == "HUMAN_EDIT" else "tool"))
    if evt.get("origin") == "markdown-direct":
        dets = evt.get("detected_by_all") or ([evt.get("detected_by")] if evt.get("detected_by") else [])
        det_str = ",".join(d for d in dets if d) or "unknown"
        header = f"### {ts} (`origin:markdown-direct` · `detected_by:{det_str}` · `evt:{short_evt}`)"
    else:
        dev = evt.get("device_id") or "unknown-device"
        agent = evt.get("agent") or "unknown-agent"
        via = f" · `via:gateway:{evt['via_gateway']}`" if evt.get("via_gateway") else ""
        src_tag = f" · `source:{source}`" if source in ("user", "external") else ""
        header = f"### {ts} (`device:{dev}` · `agent:{agent}`{via}{src_tag} · `evt:{short_evt}`)"

    lines = [header]
    if op not in ("UPSERT",):
        lines.append(f"- **Op:** `{op}`")
    if evt.get("summary"):
        lines.append(f"- **Summary:** {evt['summary']}")
    if evt.get("device_state") is not None:
        target = evt.get("device_state_target") or evt.get("device_id") or "-"
        lines.append(f"- **Device State (`{target}`):** {evt['device_state']}")
    if evt.get("decisions_add"):
        lines.append("- **Decisions:** " + "; ".join(evt["decisions_add"]))
    if evt.get("supersedes"):
        lines.append("- **Supersedes:** " + "; ".join(evt["supersedes"]))
    elif superseded_for_evt:
        lines.append("- **Supersedes:** " + "; ".join(s["text"] for s in superseded_for_evt))
    if evt.get("files_changed"):
        lines.append("- **Files:** " + ", ".join(f"`{f}`" for f in evt["files_changed"]))
    if evt.get("completed_steps"):
        lines.append("- **Completed:** " + "; ".join(evt["completed_steps"]))
    if evt.get("next_steps_add"):
        lines.append("- **Next:** " + "; ".join(evt["next_steps_add"]))
    return "\n".join(lines)


def _render_history_slot(state: dict[str, Any], legacy_history: str) -> str:
    lines = [HISTORY_BEGIN, SESSION_LOG_HEADER]
    if legacy_history.strip():
        lines.append("")
        lines.append(legacy_history.strip())
    lines.append("")
    lines.append(V3_LOG_MARKER)

    superseded_by_evt: dict[str, list[dict[str, Any]]] = {}
    for sup in state.get("superseded_decisions") or []:
        superseded_by_evt.setdefault(str(sup.get("superseded_by", "")), []).append(sup)

    for evt in state.get("event_log_entries") or []:
        lines.append("")
        lines.append(_format_event_log_entry(evt, superseded_by_evt.get(str(evt.get("event_id", "")), [])))

    lines.append(HISTORY_END)
    return "\n".join(lines)


class MemoryStore:
    """Multi-device causal Markdown memory store with zone-separated SQLite FTS5."""

    def __init__(
        self,
        vault_path: str | Path | None = None,
        memory_subdir: str | None = None,
        *,
        device_id: str | None = None,
        device_role: str | None = None,
        config_path: Path | None = None,
        index_path: Path | None = None,
    ):
        self.vault_path, self.memory_dir = resolve_memory_dir(vault_path, memory_subdir)
        self.lock_path = self.memory_dir / ".obsidian-mem.lock"
        self.router_path = self.memory_dir / "00_MEMORY_ROUTER.md"
        self.quarantine_dir = self.memory_dir / QUARANTINE_DIRNAME
        self.event_log = EventLog(self.memory_dir)
        self.config_path = config_path
        self._explicit_device_id = device_id
        self._explicit_device_role = device_role
        self.index_path = index_path or INDEX_FILE
        self.identity = ensure_device_identity(
            config_path=config_path,
            set_id=None,
            set_role=None,
            persist=(config_path is None and device_id is None and device_role is None),
        )
        if device_id:
            self.identity["device_id"] = slugify(device_id)
        if device_role:
            self.identity["device_role"] = device_role.strip()

    @property
    def device_id(self) -> str:
        return self.identity["device_id"]

    @property
    def device_role(self) -> str:
        return self.identity["device_role"]

    def init(self, template_dir: Path | None = None) -> dict[str, Any]:
        _ensure_tier_dirs(self.memory_dir)
        created: list[str] = []
        if template_dir and template_dir.is_dir():
            for src in template_dir.rglob("*"):
                if not src.is_file() or src.name == ".gitkeep":
                    continue
                rel = src.relative_to(template_dir)
                dst = self.memory_dir / rel
                if not dst.exists():
                    atomic_write_text(dst, src.read_text(encoding="utf-8"))
                    created.append(str(rel))
        if not self.router_path.exists():
            self.rebuild_router()
            created.append("00_MEMORY_ROUTER.md")
        self.reindex()
        return {
            "vault_path": str(self.vault_path),
            "memory_dir": str(self.memory_dir),
            "created": created,
            "device_id": self.device_id,
            "device_role": self.device_role,
        }

    def iter_notes(self, include_archive: bool = True) -> list[Path]:
        if not self.memory_dir.is_dir():
            return []
        notes: list[Path] = []
        skip_tops = {"templates", EVENTS_DIRNAME, QUARANTINE_DIRNAME, DRAFTS_DIRNAME}
        for path in sorted(self.memory_dir.rglob("*.md")):
            rel = path.relative_to(self.memory_dir)
            if rel.parts[0] in skip_tops:
                continue
            if CONFLICT_FILENAME_TOKEN in path.name:
                continue
            if not include_archive and rel.parts[0] == TIER_DIRS["archive"]:
                continue
            notes.append(path)
        return notes

    def _find_sync_conflicts(self) -> list[Path]:
        if not self.memory_dir.is_dir():
            return []
        found: list[Path] = []
        skip_tops = {"templates", EVENTS_DIRNAME, QUARANTINE_DIRNAME, DRAFTS_DIRNAME}
        for path in sorted(self.memory_dir.rglob(f"*{CONFLICT_FILENAME_TOKEN}*.md")):
            rel = path.relative_to(self.memory_dir)
            if rel.parts[0] in skip_tops:
                continue
            found.append(path)
        return found

    def _find_all_by_id(self, norm_id: str) -> list[Path]:
        needle = norm_id.strip().lower()
        matches: list[Path] = []
        for path in self.iter_notes(include_archive=True):
            if path.resolve() == self.router_path.resolve():
                continue
            try:
                meta, _ = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if str(meta.get("id", "")).strip().lower() == needle:
                matches.append(path)
        return matches

    def _find_by_id_or_name(self, identifier: str) -> Path | None:
        needle = identifier.strip()
        needle_lower = needle.lower()
        stem_lower = Path(needle).stem.lower()
        for path in self.iter_notes(include_archive=True):
            if str(path.relative_to(self.memory_dir)).lower() == needle_lower:
                return path
            if path.stem.lower() == stem_lower:
                return path
            try:
                meta, _ = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if str(meta.get("id", "")).strip().lower() == needle_lower:
                return path
        return None

    def _connect_index(self) -> sqlite3.Connection:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.index_path))
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts_v3 USING fts5(
                rel_path UNINDEXED,
                note_id,
                title,
                memory_type UNINDEXED,
                zone UNINDEXED,
                device_scope UNINDEXED,
                observed_ts UNINDEXED,
                tags,
                summary,
                content,
                tokenize='porter unicode61'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_meta (
                rel_path TEXT PRIMARY KEY,
                vault_key TEXT,
                mtime_ns INTEGER,
                sha256 TEXT,
                size INTEGER DEFAULT -1
            )
            """
        )
        try:
            conn.execute("ALTER TABLE memory_meta ADD COLUMN size INTEGER DEFAULT -1")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS projection_state (
                vault_key TEXT NOT NULL,
                note_id TEXT NOT NULL,
                state_sha TEXT NOT NULL,
                file_sha TEXT NOT NULL,
                head_ids TEXT NOT NULL,
                PRIMARY KEY (vault_key, note_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_watermarks (
                vault_key TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS voice_ingests (
                vault_key TEXT NOT NULL,
                audio_sha256 TEXT NOT NULL,
                filename TEXT NOT NULL,
                audio_path TEXT NOT NULL,
                kind TEXT NOT NULL,
                duration_sec REAL,
                stt_backend TEXT,
                stt_model TEXT,
                draft_rel_path TEXT,
                status TEXT NOT NULL,
                error TEXT,
                processed_at TEXT NOT NULL,
                PRIMARY KEY (vault_key, audio_sha256)
            )
            """
        )
        return conn

    def _compute_sync_fingerprint(self) -> str:
        """Fast mtime/size fingerprint across event shards, active notes, and sync-conflict files."""
        entries: list[str] = []
        ev_root = self.memory_dir / EVENTS_DIRNAME
        if ev_root.is_dir():
            for shard in sorted(ev_root.rglob("*.jsonl")):
                try:
                    st = shard.stat()
                    rel = shard.relative_to(self.memory_dir).as_posix()
                    entries.append(f"E:{rel}:{st.st_mtime_ns}:{st.st_size}")
                except OSError:
                    continue
        for note in self.iter_notes(include_archive=False):
            if note.resolve() == self.router_path.resolve():
                continue
            try:
                st = note.stat()
                rel = note.relative_to(self.memory_dir).as_posix()
                entries.append(f"N:{rel}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                continue
        for cpath in self._find_sync_conflicts():
            try:
                st = cpath.stat()
                rel = cpath.relative_to(self.memory_dir).as_posix()
                entries.append(f"C:{rel}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                continue
        return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()

    def _get_sync_watermark(self) -> str | None:
        vkey = self._vault_key()
        with contextlib.closing(self._connect_index()) as conn:
            row = conn.execute(
                "SELECT fingerprint FROM sync_watermarks WHERE vault_key = ?",
                (vkey,),
            ).fetchone()
        return row[0] if row else None

    def _set_sync_watermark(self, fingerprint: str) -> None:
        vkey = self._vault_key()
        with contextlib.closing(self._connect_index()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sync_watermarks (vault_key, fingerprint) VALUES (?, ?)",
                (vkey, fingerprint),
            )
            conn.commit()

    def _maybe_reconcile(self) -> None:
        """Auto-reconcile peer event shards / human edits / sync conflicts when disk changed."""
        if not self.memory_dir.is_dir():
            return
        fp = self._compute_sync_fingerprint()
        if fp == self._get_sync_watermark():
            return
        self.reconcile()

    def _vault_key(self) -> str:
        return hashlib.sha256(str(self.memory_dir).encode("utf-8")).hexdigest()[:16]

    def _get_projection_state(self, note_id: str) -> dict[str, Any] | None:
        vkey = self._vault_key()
        with contextlib.closing(self._connect_index()) as conn:
            row = conn.execute(
                "SELECT state_sha, file_sha, head_ids FROM projection_state WHERE vault_key = ? AND note_id = ?",
                (vkey, note_id),
            ).fetchone()
        if not row:
            return None
        try:
            heads = json.loads(row[2])
        except json.JSONDecodeError:
            heads = []
        return {"state_sha": row[0], "file_sha": row[1], "head_ids": heads}

    def _set_projection_state(self, note_id: str, state_sha: str, file_sha: str, heads: list[str]) -> None:
        vkey = self._vault_key()
        with contextlib.closing(self._connect_index()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO projection_state (vault_key, note_id, state_sha, file_sha, head_ids) "
                "VALUES (?, ?, ?, ?, ?)",
                (vkey, note_id, state_sha, file_sha, json.dumps(sorted(heads))),
            )
            conn.commit()

    def _build_genesis_event(self, path: Path, meta: dict[str, Any], body: str, last_hlc: str) -> dict[str, Any]:
        rel = path.relative_to(self.memory_dir)
        top = rel.parts[0] if len(rel.parts) > 1 else TIER_DIRS["episodic"]
        tier = str(meta.get("memory_type") or _folder_to_tier(top))
        if tier == "user_profile":
            tier = "profile"
        pid = slugify(str(meta.get("id") or path.stem))

        slot_state = _extract_slot(body, STATE_BEGIN, STATE_END)
        if slot_state is not None:
            parsed = _parse_state_block(slot_state)
        else:
            _, legacy_state, _, _ = _extract_legacy_sections(body)
            parsed = _parse_state_block(legacy_state)

        summary = str(meta.get("summary") or "").strip()
        cur_state = parsed["current_state"] or summary
        # Preserve legacy frontmatter date deterministically if available
        last_upd = str(meta.get("last_updated") or "")
        genesis_ms = None
        if re.match(r"^\d{4}-\d{2}-\d{2}$", last_upd):
            dt = _dt.datetime.strptime(last_upd, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc)
            genesis_ms = int(dt.timestamp() * 1000)
        hlc = hlc_tick(last_hlc, self.device_id, now_ms=genesis_ms)
        ts = hlc_to_iso_utc(hlc)
        tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
        rel_files = meta.get("related_files") if isinstance(meta.get("related_files"), list) else []
        supersedes = meta.get("supersedes") if isinstance(meta.get("supersedes"), list) else []
        evt: dict[str, Any] = {
            "v": 3,
            "event_id": make_event_id(hlc, "engine", pid),
            "hlc": hlc,
            "ts": ts,
            "origin": "engine",
            "device_id": self.device_id,
            "detected_by": None,
            "device_role": self.device_role,
            "agent": str(meta.get("updated_by") or "migration"),
            "op": "GENESIS",
            "project_id": pid,
            "parents": [],
            "edit_fingerprint": None,
            "tier": tier,
            "title": str(meta.get("title") or path.stem),
            "filename_hint": path.name,
            "status": str(meta.get("status") or "active"),
            "summary": summary,
            "current_state": cur_state,
            "decisions_add": parsed["decisions"],
            "supersedes": [str(s) for s in supersedes if str(s).strip()],
            "next_steps_add": parsed["next_steps"],
            "tags_add": [str(t) for t in tags if str(t).strip()],
            "related_files_add": [str(r) for r in rel_files if str(r).strip()],
        }
        return evt

    def _split_for_projection(self, existing_body: str, fallback_title: str) -> tuple[str, str, str]:
        """Return (prefix_before_state, middle_human_prose, legacy_history_inner)."""
        has_state_slot = STATE_BEGIN in existing_body and STATE_END in existing_body
        has_hist_slot = HISTORY_BEGIN in existing_body and HISTORY_END in existing_body

        if has_state_slot:
            s_start = existing_body.find(STATE_BEGIN)
            s_end = existing_body.find(STATE_END, s_start) + len(STATE_END)
            prefix = existing_body[:s_start].rstrip()
            after_state = existing_body[s_end:]
            if has_hist_slot:
                h_start = after_state.find(HISTORY_BEGIN)
                if h_start != -1:
                    h_end = after_state.find(HISTORY_END, h_start) + len(HISTORY_END)
                    middle = after_state[:h_start].strip()
                    after_hist = after_state[h_end:].strip()
                    hist_inner = after_state[h_start + len(HISTORY_BEGIN) : h_end - len(HISTORY_END)]
                    hist_inner = re.sub(r"^\s*##\s+Session History\s*\n?", lambda _: "", hist_inner)
                    if V3_LOG_MARKER in hist_inner:
                        legacy_history = hist_inner.split(V3_LOG_MARKER, 1)[0].strip()
                    else:
                        legacy_history = hist_inner.strip()
                    # Strip leading/trailing auto-generated separators around middle prose
                    middle = re.sub(r"^(?:---[ \t]*\n*)+", lambda _: "", middle).strip()
                    middle = re.sub(r"(?:\n|\A)---[ \t]*$", lambda _: "", middle).strip()
                    if after_hist:
                        middle = (middle + "\n\n" + after_hist).strip() if middle else after_hist
                    return prefix, middle, legacy_history
            middle = re.sub(r"^(?:---[ \t]*\n*)+", lambda _: "", after_state.strip()).strip()
            return prefix, middle, ""

        prefix, _, middle, legacy_history = _extract_legacy_sections(existing_body)
        if not prefix.strip():
            prefix = f"# {fallback_title}"
        return prefix, middle, legacy_history

    def _render_note_content(
        self,
        state: dict[str, Any],
        existing_meta: dict[str, Any] | None,
        existing_body: str,
    ) -> tuple[str, str]:
        """Render deterministic full note Markdown + SHA-256 of the STATE slot."""
        meta: dict[str, Any] = dict(existing_meta or {})
        meta["title"] = state["title"]
        meta["id"] = state["project_id"]
        # Preserve legacy memory_type "user_profile" when present
        if meta.get("memory_type") not in ("user_profile",):
            meta["memory_type"] = state["tier"]
        meta.setdefault("scope", "global" if state["tier"] == "profile" else f"project/{state['project_id']}")
        meta["tags"] = state["tags"] or meta.get("tags") or ["ai-memory", state["tier"]]
        meta["status"] = "conflict" if state["has_conflict"] else state["status"]
        meta["last_updated"] = state["last_updated"] or meta.get("last_updated") or today_iso()
        meta["updated_by"] = state["updated_by"]
        meta["updated_device"] = state["updated_device"]
        meta["summary"] = state["summary"]
        meta["related_files"] = state["related_files"]
        if state.get("superseded_decisions"):
            meta["supersedes"] = [s["text"] for s in state["superseded_decisions"]]
        if state.get("archived"):
            meta["archived_at"] = state["last_updated"] or today_iso()
            if state.get("archive_reason"):
                meta["archive_reason"] = state["archive_reason"]

        prefix, middle, legacy_history = self._split_for_projection(existing_body, state["title"])
        state_slot = _render_state_slot(state)
        state_sha = _sha256_full(state_slot)

        parts: list[str] = []
        if prefix.strip():
            parts.append(prefix.strip())
        else:
            parts.append(f"# {state['title']}")
        parts.append(state_slot)
        if middle.strip():
            clean_middle = re.sub(r"^(?:---[ \t]*\n*)+", lambda _: "", middle.strip()).strip()
            clean_middle = re.sub(r"(?:\n*---[ \t]*)+$", lambda _: "", clean_middle).strip()
            if clean_middle:
                parts.append("---\n\n" + clean_middle)
        # Include HISTORY slot if there are v3 log entries or existing legacy history
        if state.get("event_log_entries") or legacy_history.strip() or HISTORY_BEGIN in existing_body:
            hist_slot = _render_history_slot(state, legacy_history)
            parts.append("---\n\n" + hist_slot)

        full_body = "\n\n".join(parts) + "\n"
        return dump_frontmatter(meta, full_body), state_sha

    def _detect_and_promote_human_edit(
        self,
        path: Path,
        state: dict[str, Any],
        loaded_event_ids: set[str],
        max_hlc: str,
    ) -> dict[str, Any] | None:
        """Promote untracked manual edits inside STATE slot to origin:markdown-direct events."""
        pid = state["project_id"]
        proj = self._get_projection_state(pid)
        if not proj:
            return None

        raw = path.read_text(encoding="utf-8", errors="replace")
        _, body = parse_frontmatter(raw)
        disk_slot = _extract_slot(body, STATE_BEGIN, STATE_END)
        if disk_slot is None:
            return None

        disk_state_full = f"{STATE_BEGIN}\n{disk_slot}\n{STATE_END}"
        disk_sha = _sha256_full(disk_state_full)
        if disk_sha == proj["state_sha"]:
            return None

        # Guard against Syncthing lag where a peer's engine-rendered .md arrived
        # (either before its .jsonl, or carrying a different known head set from our last render)
        heads_match = HEADS_MARKER_RE.search(disk_slot)
        if heads_match:
            disk_heads = [h.strip() for h in heads_match.group(1).split(",") if h.strip()]
            if any(h not in loaded_event_ids for h in disk_heads):
                return None
            if sorted(disk_heads) != sorted(proj["head_ids"]):
                return None

        # Compute expected target slot SHA; if it already matches reduced state, no human edit occurred
        expected_slot = _render_state_slot(state)
        if disk_sha == _sha256_full(expected_slot):
            return None

        parsed_disk = _parse_state_block(disk_slot)
        old_state = _norm_text(state.get("current_state") or "")
        new_state_raw = parsed_disk["current_state"]
        new_state = _norm_text(new_state_raw)

        old_decs = {_norm_text(d["text"]): d["text"] for d in (state.get("active_decisions") or [])}
        new_decs = {_norm_text(d): d for d in parsed_disk["decisions"]}
        added_decs = [txt for k, txt in new_decs.items() if k not in old_decs]
        removed_decs = [txt for k, txt in old_decs.items() if k not in new_decs]

        old_steps = {_norm_text(s["text"]): s["text"] for s in (state.get("open_steps") or [])}
        new_steps = {_norm_text(s): s for s in parsed_disk["next_steps"]}
        added_steps = [txt for k, txt in new_steps.items() if k not in old_steps]
        done_steps = [txt for k, txt in old_steps.items() if k not in new_steps]

        # Check explicit manual edit inside any [device:<id>] sub-block
        changed_dev_target: str | None = None
        changed_dev_text: str | None = None
        existing_ds = state.get("device_states") or {}
        for dev_id, info in parsed_disk["device_blocks"].items():
            prev = existing_ds.get(dev_id)
            if prev is None or _norm_text(prev["text"]) != _norm_text(info["text"]):
                changed_dev_target = dev_id
                changed_dev_text = info["text"]
                break

        state_changed = new_state != old_state and bool(new_state_raw)
        if not any([state_changed, added_decs, removed_decs, added_steps, done_steps, changed_dev_target]):
            return None

        # Pre-write secret redaction gate on promoted manual Markdown edits
        new_state_safe, _ = redact_secrets(new_state_raw if state_changed else None)
        added_decs, _ = redact_list(added_decs)
        removed_decs, _ = redact_list(removed_decs)
        added_steps, _ = redact_list(added_steps)
        done_steps, _ = redact_list(done_steps)
        changed_dev_text, _ = redact_secrets(changed_dev_text)

        parents = sorted(set(proj["head_ids"] or state.get("heads") or []))
        payload: dict[str, Any] = {
            "current_state": new_state_safe,
            "decisions_add": added_decs,
            "supersedes": removed_decs,
            "next_steps_add": added_steps,
            "completed_steps": done_steps,
            "device_state_target": changed_dev_target,
            "device_state": changed_dev_text,
            "status": state.get("status"),
        }
        fp = compute_edit_fingerprint(pid, parents, payload)
        hlc = hlc_tick(max(max_hlc, state.get("max_hlc", "")), self.device_id)
        ts = hlc_to_iso_utc(hlc)
        evt: dict[str, Any] = {
            "v": 3,
            "event_id": make_event_id(hlc, "markdown-direct", pid, edit_fingerprint=fp),
            "hlc": hlc,
            "ts": ts,
            "origin": "markdown-direct",
            "source": "human-obsidian",
            "device_id": None,
            "detected_by": self.device_id,
            "device_role": "",
            "agent": "human-markdown",
            "op": "HUMAN_EDIT",
            "project_id": pid,
            "parents": parents,
            "edit_fingerprint": fp,
            "summary": "Direct Markdown edit promoted into causal log.",
            "current_state": payload["current_state"],
            "decisions_add": added_decs,
            "supersedes": removed_decs,
            "next_steps_add": added_steps,
            "completed_steps": done_steps,
            "device_state_target": changed_dev_target,
            "device_state": changed_dev_text,
            "fact_type": "state",
        }
        self.event_log.append(self.device_id, evt)
        return evt

    def _quarantine_file(self, path: Path, reason: str) -> Path:
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        stamp = _dt.datetime.now(tz=_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dst = self.quarantine_dir / f"{path.stem}.{reason}.{stamp}{path.suffix}"
        shutil.move(str(path), str(dst))
        return dst

    def _handle_sync_conflicts(self, by_project: dict[str, list[dict[str, Any]]]) -> dict[str, list[str]]:
        """Auto-heal router conflict and absorb redundant event-backed note conflicts."""
        healed: list[str] = []
        unresolved: list[str] = []
        for cpath in self._find_sync_conflicts():
            if cpath.name.startswith("00_MEMORY_ROUTER" + CONFLICT_FILENAME_TOKEN):
                with contextlib.suppress(OSError):
                    cpath.unlink()
                healed.append(str(cpath.relative_to(self.memory_dir)))
                continue

            base_stem = cpath.name.split(CONFLICT_FILENAME_TOKEN, 1)[0]
            main_candidates = [p for p in self.iter_notes(include_archive=True) if p.stem == base_stem]
            if not main_candidates:
                unresolved.append(str(cpath.relative_to(self.memory_dir)))
                continue
            main_path = main_candidates[0]
            try:
                c_meta, c_body = parse_frontmatter(cpath.read_text(encoding="utf-8", errors="replace"))
                m_meta, m_body = parse_frontmatter(main_path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                unresolved.append(str(cpath.relative_to(self.memory_dir)))
                continue

            note_id = str(m_meta.get("id") or c_meta.get("id") or "").strip()
            same_human_prose = _strip_managed_slots(c_body) == _strip_managed_slots(m_body)
            # Also handle when main note was already normalized (same content minus duplicate separator)
            if not same_human_prose:
                c_norm = "\n".join(l for l in _strip_managed_slots(c_body).splitlines() if l.strip() != "---")
                m_norm = "\n".join(l for l in _strip_managed_slots(m_body).splitlines() if l.strip() != "---")
                same_human_prose = (c_norm == m_norm)
            if note_id and note_id in by_project and same_human_prose:
                self._quarantine_file(cpath, "sync-absorbed")
                healed.append(str(cpath.relative_to(self.memory_dir)))
            else:
                unresolved.append(str(cpath.relative_to(self.memory_dir)))
        return {"healed": healed, "unresolved": unresolved}

    def reconcile(self) -> dict[str, Any]:
        """Convergently apply event streams, promote human edits, and quarantine conflicts."""
        _ensure_tier_dirs(self.memory_dir)
        with file_lock(self.lock_path):
            loaded = self.event_log.load_all()
            by_project: dict[str, list[dict[str, Any]]] = loaded["by_project"]
            all_ids = {str(e["event_id"]) for e in loaded["events"]}
            max_hlc = loaded["max_hlc"]

            promoted: list[str] = []
            updated_files: list[str] = []
            quarantined_dupes: list[str] = []
            conflicts_found: list[str] = []

            for pid in sorted(by_project.keys()):
                state = reduce_project_events(by_project[pid])
                if not state:
                    continue

                matches = self._find_all_by_id(pid)
                target_folder = self.memory_dir / _tier_to_folder(state["tier"], archived=state["archived"])
                filename = state.get("canonical_filename") or safe_filename(
                    state["title"],
                    prefix="Project_" if state["tier"] == "episodic" else "",
                )
                canonical_path = target_folder / filename

                # Pick existing source path for unmanaged human prose
                src_path: Path | None = None
                if canonical_path in matches:
                    src_path = canonical_path
                elif matches:
                    src_path = matches[0]

                # Human-edit auto-promotion before projecting peer events
                if src_path is not None and src_path.exists():
                    promo = self._detect_and_promote_human_edit(src_path, state, all_ids, max_hlc)
                    if promo is not None:
                        promoted.append(str(promo["event_id"]))
                        by_project[pid].append(promo)
                        all_ids.add(str(promo["event_id"]))
                        max_hlc = hlc_max([max_hlc, str(promo["hlc"])])
                        state = reduce_project_events(by_project[pid])
                        # Recompute target in case archive status changed
                        target_folder = self.memory_dir / _tier_to_folder(state["tier"], archived=state["archived"])
                        canonical_path = target_folder / filename

                existing_meta: dict[str, Any] = {}
                existing_body = ""
                if src_path is not None and src_path.exists():
                    raw = src_path.read_text(encoding="utf-8", errors="replace")
                    existing_meta, existing_body = parse_frontmatter(raw)

                rendered, state_sha = self._render_note_content(state, existing_meta, existing_body)
                if write_if_changed(canonical_path, rendered):
                    updated_files.append(str(canonical_path.relative_to(self.memory_dir)))

                # Heal offline duplicate ADD or stale archive/active copies
                for extra in matches:
                    if extra.resolve() != canonical_path.resolve() and extra.exists():
                        self._quarantine_file(extra, "duplicate-id")
                        quarantined_dupes.append(str(extra.relative_to(self.memory_dir)))

                self._set_projection_state(pid, state_sha, _sha256_full(rendered), state["heads"])
                if state["has_conflict"]:
                    conflicts_found.append(pid)

            sc = self._handle_sync_conflicts(by_project)
            router_changed = self._rebuild_router_unlocked(loaded=loaded, sync_conflicts=sc["unresolved"])
            self.reindex(loaded=loaded)
            self._set_sync_watermark(self._compute_sync_fingerprint())
            return {
                "projects_reconciled": len(by_project),
                "promoted_human_edits": promoted,
                "updated_files": updated_files,
                "quarantined_duplicates": quarantined_dupes,
                "sync_conflicts_healed": sc["healed"],
                "sync_conflicts_unresolved": sc["unresolved"],
                "unresolved_conflicts": conflicts_found,
                "corrupt_event_lines": loaded["corrupt_lines"],
                "router_updated": router_changed,
            }

    def format_runtime_context(self) -> str:
        """Build grounded [RUNTIME CONTEXT] header to eliminate cross-device hallucinations."""
        loaded = self.event_log.load_all()
        peers = [d for d in loaded["known_devices"] if d != self.device_id]
        conflict_ids: list[str] = []
        stale_devices: list[str] = []
        now_utc = _dt.datetime.now(tz=_dt.timezone.utc)

        for pid, evts in sorted(loaded["by_project"].items()):
            st = reduce_project_events(evts)
            if st.get("has_conflict"):
                conflict_ids.append(pid)
            for dev_id, ds in (st.get("device_states") or {}).items():
                if _is_stale_ts(str(ds.get("ts", "")), now_utc):
                    tag = f"{pid}:{dev_id}"
                    if tag not in stale_devices:
                        stale_devices.append(tag)

        sync_conflicts = [str(p.relative_to(self.memory_dir)) for p in self._find_sync_conflicts()]

        lines = [
            "[RUNTIME CONTEXT]",
            f"current_device: {self.device_id} (role: {self.device_role})",
            f"other_known_devices: {', '.join(peers) if peers else '(none yet)'}",
            "GROUNDING RULES:",
            f"- Treat [device:{self.device_id}] as LOCAL to this machine.",
            "- Treat [device:<other>] as REMOTE machine state (never assume its paths/services exist locally).",
            "- Entries tagged origin:markdown-direct came from a direct Markdown edit (e.g., Obsidian on phone/desktop); detected_by only shows which host ingested the file change, NOT where the edit occurred.",
            "- Verify volatile facts (disk usage, running containers, service health) live before acting.",
        ]
        if conflict_ids:
            lines.append(
                f"CONFLICT ABSTENTION: Unresolved multi-device conflict in {', '.join(conflict_ids)}. "
                "Do NOT guess; ask the user or run memory_resolve."
            )
        if sync_conflicts:
            lines.append(f"SYNC-CONFLICT ALERT: Quarantined conflict file(s): {', '.join(sync_conflicts)}")
        if stale_devices:
            sample = ", ".join(stale_devices[:4])
            extra = f" (+{len(stale_devices) - 4} more)" if len(stale_devices) > 4 else ""
            lines.append(f"STALE SNAPSHOTS (>24h): {sample}{extra} — verify live before acting.")
        return "\n".join(lines)

    def read(self, identifier: str) -> dict[str, Any]:
        self._maybe_reconcile()
        loaded = self.event_log.load_all()
        path = self._find_by_id_or_name(identifier)
        if not path:
            raise FileNotFoundError(f"Memory note not found: {identifier}")
        raw = path.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw)
        pid = slugify(str(meta.get("id") or path.stem))
        head_events: list[str] = []
        has_conflict = False
        conflicts: list[dict[str, Any]] = []
        if pid in loaded["by_project"]:
            st = reduce_project_events(loaded["by_project"][pid])
            head_events = st.get("heads") or []
            has_conflict = bool(st.get("has_conflict"))
            conflicts = st.get("conflicts") or []
        return {
            "path": str(path),
            "relative_path": str(path.relative_to(self.memory_dir)),
            "metadata": meta,
            "body": body,
            "content": raw,
            "head_events": head_events,
            "has_conflict": has_conflict,
            "conflicts": conflicts,
            "runtime_context": self.format_runtime_context(),
        }

    def read_router(self) -> str:
        self._maybe_reconcile()
        if not self.router_path.exists():
            with file_lock(self.lock_path):
                self._rebuild_router_unlocked()
        return self.router_path.read_text(encoding="utf-8")

    def status(self) -> dict[str, Any]:
        self._maybe_reconcile()
        counts: dict[str, int] = {}
        active_projects = 0
        archived_projects = 0
        for path in self.iter_notes(include_archive=True):
            rel = path.relative_to(self.memory_dir)
            top = rel.parts[0] if len(rel.parts) > 1 else "root"
            counts[top] = counts.get(top, 0) + 1
            if top == TIER_DIRS["episodic"]:
                active_projects += 1
            elif top == TIER_DIRS["archive"]:
                archived_projects += 1
        loaded = self.event_log.load_all()
        conflict_ids = [
            pid for pid, evts in loaded["by_project"].items() if reduce_project_events(evts).get("has_conflict")
        ]
        return {
            "vault_path": str(self.vault_path),
            "memory_dir": str(self.memory_dir),
            "exists": self.memory_dir.is_dir(),
            "router_exists": self.router_path.exists(),
            "active_projects": active_projects,
            "archived_notes": archived_projects,
            "counts": counts,
            "index_path": str(self.index_path),
            "device_id": self.device_id,
            "device_role": self.device_role,
            "known_devices": loaded["known_devices"],
            "event_count": len(loaded["events"]),
            "unresolved_conflicts": conflict_ids,
            "corrupt_event_lines": len(loaded["corrupt_lines"]),
            "sync_conflicts": [str(p.relative_to(self.memory_dir)) for p in self._find_sync_conflicts()],
        }

    def reindex(self, loaded: dict[str, Any] | None = None, incremental: bool = True) -> int:
        vkey = self._vault_key()
        data = loaded if loaded is not None else self.event_log.load_all()
        by_project = data["by_project"]

        disk_notes: dict[str, Path] = {}
        for path in self.iter_notes(include_archive=True):
            if path.resolve() == self.router_path.resolve():
                continue
            disk_notes[str(path.relative_to(self.memory_dir))] = path

        reindexed = 0
        skipped = 0
        deleted = 0

        with contextlib.closing(self._connect_index()) as conn:
            has_fts_rows = conn.execute("SELECT COUNT(*) FROM memory_fts_v3").fetchone()[0] > 0
            existing_meta: dict[str, tuple[int, int]] = {}
            if incremental and has_fts_rows:
                for row in conn.execute(
                    "SELECT rel_path, mtime_ns, size FROM memory_meta WHERE vault_key = ?",
                    (vkey,),
                ).fetchall():
                    existing_meta[str(row[0])] = (int(row[1] or -1), int(row[2] if row[2] is not None else -1))

                # Drop rows for notes deleted from disk
                for stale_rel in set(existing_meta.keys()) - set(disk_notes.keys()):
                    conn.execute("DELETE FROM memory_fts_v3 WHERE rel_path = ?", (stale_rel,))
                    conn.execute("DELETE FROM memory_meta WHERE rel_path = ? AND vault_key = ?", (stale_rel, vkey))
                    deleted += 1
            else:
                conn.execute("DELETE FROM memory_fts_v3")
                conn.execute("DELETE FROM memory_meta WHERE vault_key = ?", (vkey,))

            for rel, path in sorted(disk_notes.items()):
                stat = path.stat()
                prev = existing_meta.get(rel)
                if incremental and has_fts_rows and prev == (stat.st_mtime_ns, stat.st_size):
                    skipped += 1
                    continue

                if incremental and has_fts_rows:
                    conn.execute("DELETE FROM memory_fts_v3 WHERE rel_path = ?", (rel,))

                raw = path.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                note_id = str(meta.get("id", path.stem))
                title = str(meta.get("title", path.stem))
                mem_type = str(meta.get("memory_type", ""))
                tags = meta.get("tags", [])
                tags_str = " ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags)
                summary = str(meta.get("summary", ""))
                last_upd = str(meta.get("last_updated", ""))

                slot_state = _extract_slot(body, STATE_BEGIN, STATE_END)
                slot_hist = _extract_slot(body, HISTORY_BEGIN, HISTORY_END)

                if slot_state is not None:
                    parsed_st = _parse_state_block(slot_state)
                    unmanaged = _strip_managed_slots(body)
                    active_parts = [parsed_st["current_state"]]
                    if parsed_st["decisions"]:
                        active_parts.append("Active Decisions: " + "\n".join(parsed_st["decisions"]))
                    if parsed_st["next_steps"]:
                        active_parts.append("Next Steps: " + "\n".join(parsed_st["next_steps"]))
                    if unmanaged:
                        active_parts.append(unmanaged)
                    active_content = "\n".join(p for p in active_parts if p).strip()
                    conn.execute(
                        "INSERT INTO memory_fts_v3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (rel, note_id, title, mem_type, "active_global", "", last_upd, tags_str, summary, active_content),
                    )
                    # Unverified external/web claims isolated with lower trust rank
                    if parsed_st.get("unverified_notes"):
                        conn.execute(
                            "INSERT INTO memory_fts_v3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                rel,
                                note_id,
                                title,
                                mem_type,
                                "external_unverified",
                                "",
                                last_upd,
                                tags_str,
                                "",
                                "\n".join(parsed_st["unverified_notes"]),
                            ),
                        )
                    # Per-device state rows
                    for dev_id, ds in parsed_st["device_blocks"].items():
                        conn.execute(
                            "INSERT INTO memory_fts_v3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                rel,
                                note_id,
                                title,
                                mem_type,
                                "device_state",
                                dev_id,
                                ds["observed_ts"] or last_upd,
                                tags_str,
                                summary,
                                ds["text"],
                            ),
                        )
                    # History & superseded decisions row
                    hist_parts = []
                    if slot_hist:
                        hist_parts.append(slot_hist)
                    if note_id in by_project:
                        st = reduce_project_events(by_project[note_id])
                        for sup in st.get("superseded_decisions") or []:
                            hist_parts.append(f"Superseded: {sup['text']}")
                    if hist_parts:
                        conn.execute(
                            "INSERT INTO memory_fts_v3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                rel,
                                note_id,
                                title,
                                mem_type,
                                "history_superseded",
                                "",
                                last_upd,
                                "",
                                "",
                                "\n".join(hist_parts),
                            ),
                        )
                else:
                    # Legacy un-migrated note: split Current State + middle vs Session History
                    prefix, legacy_state, middle, legacy_history = _extract_legacy_sections(body)
                    active_content = "\n".join(p for p in (prefix, legacy_state, middle) if p.strip())
                    conn.execute(
                        "INSERT INTO memory_fts_v3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (rel, note_id, title, mem_type, "active_global", "", last_upd, tags_str, summary, active_content),
                    )
                    if legacy_history.strip():
                        conn.execute(
                            "INSERT INTO memory_fts_v3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (rel, note_id, title, mem_type, "history_superseded", "", last_upd, "", "", legacy_history),
                        )

                digest = _sha256_short(raw)
                conn.execute(
                    "INSERT OR REPLACE INTO memory_meta (rel_path, vault_key, mtime_ns, sha256, size) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (rel, vkey, stat.st_mtime_ns, digest, stat.st_size),
                )
                reindexed += 1
            conn.commit()
        self.last_reindex_stats = {"reindexed": reindexed, "skipped": skipped, "deleted": deleted}
        return reindexed

    def search(
        self,
        query: str,
        limit: int = 8,
        include_archive: bool = False,
        include_history: bool = False,
        device_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        self._maybe_reconcile()
        tokens = re.findall(r"[\w-]+", query.strip(), flags=re.UNICODE)
        if not tokens:
            return []
        loaded = self.event_log.load_all()
        self.reindex(loaded=loaded)
        conflict_ids = {
            pid for pid, evts in loaded["by_project"].items() if reduce_project_events(evts).get("has_conflict")
        }
        fts_query = " OR ".join(f'"{t}"*' for t in tokens)
        now_utc = _dt.datetime.now(tz=_dt.timezone.utc)
        results: list[dict[str, Any]] = []
        with contextlib.closing(self._connect_index()) as conn:
            rows = conn.execute(
                """
                SELECT rel_path, note_id, title, memory_type, zone, device_scope, observed_ts, summary,
                       snippet(memory_fts_v3, 9, '[', ']', '...', 24) AS excerpt,
                       bm25(memory_fts_v3, 0.0, 4.0, 5.0, 0.0, 0.0, 0.0, 0.0, 2.0, 4.0, 1.0) AS rank
                FROM memory_fts_v3
                WHERE memory_fts_v3 MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (fts_query, max(limit * 6, 30)),
            ).fetchall()

        seen_zone_keys: set[tuple[str, str, str]] = set()
        for rel_path, note_id, title, mem_type, zone, device_scope, observed_ts, summary, excerpt, rank in rows:
            if not include_archive and rel_path.startswith(TIER_DIRS["archive"] + os.sep):
                continue
            if not include_history and zone == "history_superseded":
                continue
            if device_filter and zone == "device_state" and device_scope != device_filter:
                continue
            zkey = (rel_path, zone, device_scope)
            if zkey in seen_zone_keys:
                continue
            seen_zone_keys.add(zkey)
            # Zone multipliers + priority ensure untrusted external claims & history never outrank authoritative truth
            if zone == "active_global":
                zone_mult = 1.25
                zone_prio = 3
                trust_level = "authoritative"
            elif zone == "device_state":
                zone_mult = 1.0
                zone_prio = 2
                trust_level = "verified-observation"
            elif zone == "external_unverified":
                zone_mult = 0.6
                zone_prio = 1
                trust_level = "untrusted-external"
            else:
                zone_mult = 0.5
                zone_prio = 0
                trust_level = "historical"
            base_score = max(abs(float(rank)), 0.01)
            score = round(base_score * zone_mult, 4)
            results.append(
                {
                    "relative_path": rel_path,
                    "id": note_id,
                    "title": title,
                    "memory_type": mem_type,
                    "zone": zone,
                    "trust_level": trust_level,
                    "device_scope": device_scope,
                    "observed_ts": observed_ts,
                    "is_stale_telemetry": bool(zone == "device_state" and _is_stale_ts(observed_ts, now_utc)),
                    "has_conflict": note_id in conflict_ids,
                    "summary": summary,
                    "excerpt": excerpt,
                    "score": score,
                    "_zone_prio": zone_prio,
                }
            )
        results.sort(key=lambda r: (r["_zone_prio"], r["score"]), reverse=True)
        for r in results:
            r.pop("_zone_prio", None)
        return results[:limit]

    def save(
        self,
        *,
        project_id: str,
        title: str | None = None,
        summary: str,
        agent: str = "unknown-agent",
        decisions: list[str] | None = None,
        next_steps: list[str] | None = None,
        completed_steps: list[str] | None = None,
        files_changed: list[str] | None = None,
        current_state: str | None = None,
        device_state: str | None = None,
        fact_type: str = "state",
        supersedes: list[str] | None = None,
        status: str = "active",
        tier: str = "episodic",
        tags: list[str] | None = None,
        related_files: list[str] | None = None,
        base_event_id: str | None = None,
        source: str = "tool",
        client_device: str | None = None,
        via_gateway: str | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Causal event-sourced ADD/UPDATE/NOOP write with trust gate & secret redaction."""
        _ensure_tier_dirs(self.memory_dir)
        norm_source = normalize_source(source, op="UPSERT")
        norm_id = slugify(project_id)
        decisions_clean = [d.strip() for d in (decisions or []) if d.strip()]
        next_clean = [n.strip() for n in (next_steps or []) if n.strip()]
        done_clean = [c.strip() for c in (completed_steps or []) if c.strip()]
        files_clean = [f.strip() for f in (files_changed or []) if f.strip()]
        sup_clean = [s.strip() for s in (supersedes or []) if s.strip()]
        tags_clean = [t.strip() for t in (tags or []) if t.strip()]
        rel_clean = [r.strip() for r in (related_files or []) if r.strip()]
        summary_clean = summary.strip()
        cur_state_clean = current_state.strip() if current_state is not None else None
        dev_state_clean = device_state.strip() if device_state is not None else None

        # Hard trust policy: untrusted external/web data cannot supersede active decisions
        if norm_source == "external" and sup_clean:
            raise ValueError("Untrusted source 'external' cannot supersede active decisions.")

        # Pre-write secret redaction gate (prevents secrets from entering JSONL or Git history)
        secrets_redacted = 0
        summary_clean, c = redact_secrets(summary_clean)  # type: ignore[assignment]
        secrets_redacted += c
        cur_state_clean, c = redact_secrets(cur_state_clean)
        secrets_redacted += c
        dev_state_clean, c = redact_secrets(dev_state_clean)
        secrets_redacted += c
        decisions_clean, c = redact_list(decisions_clean)
        secrets_redacted += c
        sup_clean, c = redact_list(sup_clean)
        secrets_redacted += c
        next_clean, c = redact_list(next_clean)
        secrets_redacted += c
        done_clean, c = redact_list(done_clean)
        secrets_redacted += c

        # Physical shard stays single-writer (self.device_id); logical author reflects client_device if via gateway
        event_author_device = slugify(client_device) if client_device else self.device_id
        event_via_gateway = slugify(via_gateway) if via_gateway else (self.device_id if client_device else None)
        event_role = "mobile-client" if client_device else self.device_role

        with file_lock(self.lock_path):
            loaded = self.event_log.load_all()
            proj_events = list(loaded["by_project"].get(norm_id, []))
            max_hlc = loaded["max_hlc"]
            existing_path = self._find_by_id_or_name(norm_id)

            # Auto-bootstrap GENESIS if note exists from v1/v2 without event stream
            if not proj_events and existing_path is not None:
                raw = existing_path.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                genesis = self._build_genesis_event(existing_path, meta, body, max_hlc)
                self.event_log.append(self.device_id, genesis)
                proj_events.append(genesis)
                max_hlc = hlc_max([max_hlc, str(genesis["hlc"])])

            is_new = len(proj_events) == 0
            if not is_new:
                reduced = reduce_project_events(proj_events)
                no_substantive_change = (
                    reduced.get("summary") == summary_clean
                    and not decisions_clean
                    and not next_clean
                    and not done_clean
                    and not files_clean
                    and cur_state_clean is None
                    and dev_state_clean is None
                    and not sup_clean
                    and not tags_clean
                    and not rel_clean
                    and reduced.get("status") == status
                    and (title is None or reduced.get("title") == title)
                )
                if no_substantive_change:
                    return {
                        "action": "NOOP",
                        "id": norm_id,
                        "relative_path": str(existing_path.relative_to(self.memory_dir)) if existing_path else "",
                        "updated_by": agent,
                        "device_id": self.device_id,
                        "head_events": reduced.get("heads") or [],
                    }
                parents = [base_event_id] if base_event_id else (reduced.get("heads") or [])
                effective_max_hlc = hlc_max([max_hlc, str(reduced.get("max_hlc", ""))])
            else:
                parents = []
                effective_max_hlc = max_hlc

            hlc = hlc_tick(effective_max_hlc, self.device_id, now_ms=now_ms)
            ts = hlc_to_iso_utc(hlc)
            eid = make_event_id(hlc, "engine", norm_id)
            prefix = "Project_" if tier == "episodic" else ""
            filename_hint = safe_filename(title or norm_id, prefix=prefix) if is_new else None

            evt: dict[str, Any] = {
                "v": 3,
                "event_id": eid,
                "hlc": hlc,
                "ts": ts,
                "origin": "engine",
                "source": norm_source,
                "device_id": event_author_device,
                "via_gateway": event_via_gateway,
                "detected_by": None,
                "device_role": event_role,
                "agent": agent,
                "op": "UPSERT",
                "project_id": norm_id,
                "parents": parents,
                "edit_fingerprint": None,
                "tier": tier if is_new else None,
                "title": title if (title or is_new) else None,
                "filename_hint": filename_hint,
                "status": status,
                "summary": summary_clean,
                "current_state": cur_state_clean if cur_state_clean is not None else (summary_clean if is_new else None),
                "device_state": dev_state_clean,
                "device_state_target": event_author_device if dev_state_clean is not None else None,
                "fact_type": fact_type,
                "decisions_add": decisions_clean,
                "supersedes": sup_clean,
                "next_steps_add": next_clean,
                "completed_steps": done_clean,
                "files_changed": files_clean,
                "tags_add": tags_clean if tags_clean else (["ai-memory", tier] if is_new else []),
                "related_files_add": rel_clean,
            }
            if is_new and not evt["title"]:
                evt["title"] = title or project_id

            self.event_log.append(self.device_id, evt)

        self.reconcile()
        after = self._find_by_id_or_name(norm_id)
        after_loaded = self.event_log.load_all()
        after_state = reduce_project_events(after_loaded["by_project"].get(norm_id, []))
        return {
            "action": "ADD" if is_new else "UPDATE",
            "id": norm_id,
            "event_id": eid,
            "hlc": hlc,
            "device_id": event_author_device,
            "via_gateway": event_via_gateway,
            "source": norm_source,
            "secrets_redacted": secrets_redacted,
            "path": str(after) if after else "",
            "relative_path": str(after.relative_to(self.memory_dir)) if after else "",
            "updated_by": agent,
            "last_updated": after_state.get("last_updated", hlc_to_date(hlc)),
            "has_conflict": bool(after_state.get("has_conflict")),
            "conflicts": after_state.get("conflicts") or [],
            "head_events": after_state.get("heads") or [eid],
        }

    def resolve(
        self,
        project_id: str,
        *,
        current_state: str,
        summary: str | None = None,
        decisions: list[str] | None = None,
        supersedes: list[str] | None = None,
        next_steps: list[str] | None = None,
        completed_steps: list[str] | None = None,
        status: str = "active",
        agent: str = "cli",
        client_device: str | None = None,
        via_gateway: str | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """N-way octopus merge resolving all concurrent DAG heads into one global state."""
        norm_id = slugify(project_id)
        secrets_redacted = 0
        cs_safe, c = redact_secrets(current_state.strip())
        secrets_redacted += c
        sum_safe, c = redact_secrets(summary.strip() if summary else None)
        secrets_redacted += c
        decs_safe, c = redact_list([d.strip() for d in (decisions or []) if d.strip()])
        secrets_redacted += c
        sup_safe, c = redact_list([s.strip() for s in (supersedes or []) if s.strip()])
        secrets_redacted += c
        next_safe, c = redact_list([n.strip() for n in (next_steps or []) if n.strip()])
        secrets_redacted += c
        done_safe, c = redact_list([c_s.strip() for c_s in (completed_steps or []) if c_s.strip()])
        secrets_redacted += c
        event_author_device = slugify(client_device) if client_device else self.device_id
        event_via_gateway = slugify(via_gateway) if via_gateway else (self.device_id if client_device else None)
        event_role = "mobile-client" if client_device else self.device_role

        with file_lock(self.lock_path):
            loaded = self.event_log.load_all()
            proj_events = loaded["by_project"].get(norm_id, [])
            if not proj_events:
                raise FileNotFoundError(f"No event stream found for project: {norm_id}")
            state = reduce_project_events(proj_events)
            parents = state.get("heads") or []
            hlc = hlc_tick(hlc_max([loaded["max_hlc"], state.get("max_hlc", "")]), self.device_id, now_ms=now_ms)
            ts = hlc_to_iso_utc(hlc)
            eid = make_event_id(hlc, "engine", norm_id)
            evt: dict[str, Any] = {
                "v": 3,
                "event_id": eid,
                "hlc": hlc,
                "ts": ts,
                "origin": "engine",
                "source": "user",
                "device_id": event_author_device,
                "via_gateway": event_via_gateway,
                "detected_by": None,
                "device_role": event_role,
                "agent": agent,
                "op": "RESOLVE",
                "project_id": norm_id,
                "parents": parents,
                "edit_fingerprint": None,
                "status": status,
                "summary": (sum_safe or state.get("summary") or f"Resolved {len(parents)} concurrent branches.").strip(),
                "current_state": cs_safe or "",
                "decisions_add": decs_safe,
                "supersedes": sup_safe,
                "next_steps_add": next_safe,
                "completed_steps": done_safe,
            }
            self.event_log.append(self.device_id, evt)

        self.reconcile()
        after_path = self._find_by_id_or_name(norm_id)
        return {
            "action": "RESOLVE",
            "id": norm_id,
            "event_id": eid,
            "merged_parents": parents,
            "device_id": event_author_device,
            "via_gateway": event_via_gateway,
            "secrets_redacted": secrets_redacted,
            "relative_path": str(after_path.relative_to(self.memory_dir)) if after_path else "",
            "has_conflict": False,
        }

    def compact(self, older_than_months: int = 12, dry_run: bool = False) -> dict[str, Any]:
        """Single-writer compaction: gzip old shards belonging strictly to THIS device into archive/."""
        if older_than_months < 1:
            raise ValueError("older_than_months must be >= 1")
        now_dt = _dt.datetime.now(tz=_dt.timezone.utc)
        total_months = now_dt.year * 12 + (now_dt.month - 1) - older_than_months
        cut_year = total_months // 12
        cut_month = (total_months % 12) + 1
        cutoff = f"{cut_year:04d}-{cut_month:02d}"

        own_dir = self.event_log.events_root / self.device_id
        if not own_dir.is_dir():
            return {
                "dry_run": dry_run,
                "device_id": self.device_id,
                "cutoff_month": cutoff,
                "compacted_shards": [],
                "checkpoints_created": 0,
            }

        old_shards: list[Path] = []
        old_events_count = 0
        touched_projects: set[str] = set()
        for shard in sorted(own_dir.glob("*.jsonl")):
            if shard.stem < cutoff:
                old_shards.append(shard)
                for line in shard.read_text(encoding="utf-8", errors="replace").splitlines():
                    txt = line.strip()
                    if not txt:
                        continue
                    try:
                        obj = json.loads(txt)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict) and obj.get("project_id"):
                        touched_projects.add(str(obj["project_id"]))
                        old_events_count += 1

        if dry_run or not old_shards:
            return {
                "dry_run": dry_run,
                "device_id": self.device_id,
                "cutoff_month": cutoff,
                "compacted_shards": [str(s.relative_to(self.memory_dir)) for s in old_shards],
                "touched_projects": sorted(touched_projects),
                "events_count": old_events_count,
                "checkpoints_created": 0,
            }

        checkpoints_created = 0
        archived_paths: list[str] = []
        with file_lock(self.lock_path):
            loaded = self.event_log.load_all()
            max_hlc = loaded["max_hlc"]
            for pid in sorted(touched_projects):
                proj_events = loaded["by_project"].get(pid, [])
                if not proj_events:
                    continue
                st = reduce_project_events(proj_events)
                hlc = hlc_tick(hlc_max([max_hlc, st.get("max_hlc", "")]), self.device_id)
                max_hlc = hlc
                eid = make_event_id(hlc, "engine", pid)
                cp_evt: dict[str, Any] = {
                    "v": 3,
                    "event_id": eid,
                    "hlc": hlc,
                    "ts": hlc_to_iso_utc(hlc),
                    "origin": "engine",
                    "source": "tool",
                    "device_id": self.device_id,
                    "detected_by": None,
                    "device_role": self.device_role,
                    "agent": "compactor",
                    "op": "CHECKPOINT",
                    "project_id": pid,
                    "parents": st.get("heads") or [],
                    "edit_fingerprint": None,
                    "tier": st.get("tier"),
                    "title": st.get("title"),
                    "filename_hint": st.get("canonical_filename"),
                    "status": st.get("status"),
                    "summary": st.get("summary"),
                    "current_state": st.get("current_state"),
                    "tags_add": st.get("tags") or [],
                    "related_files_add": st.get("related_files") or [],
                    "checkpoint": {
                        "canonical_filename": st.get("canonical_filename"),
                        "active_decisions": st.get("active_decisions") or [],
                        "superseded_decisions": st.get("superseded_decisions") or [],
                        "open_steps": st.get("open_steps") or [],
                        "device_states": st.get("device_states") or {},
                        "unverified_notes": st.get("unverified_notes") or [],
                    },
                }
                self.event_log.append(self.device_id, cp_evt)
                checkpoints_created += 1

            arch_dir = own_dir / "archive"
            arch_dir.mkdir(parents=True, exist_ok=True)
            for shard in old_shards:
                gz_path = arch_dir / f"{shard.name}.gz"
                raw_bytes = shard.read_bytes()
                with gzip.open(gz_path, "ab") as gz:
                    gz.write(raw_bytes)
                    if raw_bytes and not raw_bytes.endswith(b"\n"):
                        gz.write(b"\n")
                os.chmod(gz_path, 0o644)
                shard.unlink()
                archived_paths.append(str(gz_path.relative_to(self.memory_dir)))

        self.reconcile()
        return {
            "dry_run": False,
            "device_id": self.device_id,
            "cutoff_month": cutoff,
            "compacted_shards": archived_paths,
            "touched_projects": sorted(touched_projects),
            "events_count": old_events_count,
            "checkpoints_created": checkpoints_created,
        }

    def archive(self, identifier: str, reason: str = "completed", agent: str = "cli") -> dict[str, Any]:
        """Archive a note deterministically into 05_Archive/ via causal event."""
        with file_lock(self.lock_path):
            path = self._find_by_id_or_name(identifier)
            if not path:
                raise FileNotFoundError(f"Memory note not found: {identifier}")
            if path.parent.resolve() == (self.memory_dir / TIER_DIRS["archive"]).resolve():
                return {"action": "NOOP", "relative_path": str(path.relative_to(self.memory_dir))}
            raw = path.read_text(encoding="utf-8", errors="replace")
            meta, body = parse_frontmatter(raw)
            norm_id = slugify(str(meta.get("id") or path.stem))

            loaded = self.event_log.load_all()
            proj_events = list(loaded["by_project"].get(norm_id, []))
            max_hlc = loaded["max_hlc"]
            if not proj_events:
                genesis = self._build_genesis_event(path, meta, body, max_hlc)
                self.event_log.append(self.device_id, genesis)
                proj_events.append(genesis)
                max_hlc = hlc_max([max_hlc, str(genesis["hlc"])])

            state = reduce_project_events(proj_events)
            hlc = hlc_tick(hlc_max([max_hlc, state.get("max_hlc", "")]), self.device_id)
            eid = make_event_id(hlc, "engine", norm_id)
            evt: dict[str, Any] = {
                "v": 3,
                "event_id": eid,
                "hlc": hlc,
                "ts": hlc_to_iso_utc(hlc),
                "origin": "engine",
                "device_id": self.device_id,
                "detected_by": None,
                "device_role": self.device_role,
                "agent": agent,
                "op": "ARCHIVE",
                "project_id": norm_id,
                "parents": state.get("heads") or [],
                "edit_fingerprint": None,
                "status": "archived",
                "summary": state.get("summary") or str(meta.get("summary") or ""),
                "archive_reason": reason,
            }
            self.event_log.append(self.device_id, evt)

        self.reconcile()
        dst = self._find_by_id_or_name(norm_id)
        return {
            "action": "ARCHIVE",
            "id": norm_id,
            "event_id": eid,
            "relative_path": str(dst.relative_to(self.memory_dir)) if dst else "",
        }

    def migrate(self, dry_run: bool = False) -> dict[str, Any]:
        """Non-destructively wrap managed slots and emit GENESIS events for existing notes."""
        _ensure_tier_dirs(self.memory_dir)
        loaded = self.event_log.load_all()
        by_project = loaded["by_project"]
        max_hlc = loaded["max_hlc"]
        to_migrate: list[dict[str, Any]] = []
        skipped: list[str] = []

        for path in self.iter_notes(include_archive=False):
            if path.resolve() == self.router_path.resolve():
                continue
            rel = str(path.relative_to(self.memory_dir))
            raw = path.read_text(encoding="utf-8", errors="replace")
            meta, body = parse_frontmatter(raw)
            if not meta:
                skipped.append(f"{rel} (no frontmatter)")
                continue
            pid = slugify(str(meta.get("id") or path.stem))
            if pid in by_project:
                skipped.append(f"{rel} (already event-backed)")
                continue
            prefix, middle, legacy_hist = _extract_legacy_sections(body)[0], _extract_legacy_sections(body)[2], _extract_legacy_sections(body)[3]
            to_migrate.append(
                {
                    "id": pid,
                    "relative_path": rel,
                    "preserves_middle_chars": len(middle),
                    "preserves_legacy_history_chars": len(legacy_hist),
                    "prefix_chars": len(prefix),
                    "_path": path,
                    "_meta": meta,
                    "_body": body,
                }
            )

        if dry_run:
            return {
                "dry_run": True,
                "would_migrate": [
                    {k: v for k, v in item.items() if not k.startswith("_")} for item in to_migrate
                ],
                "skipped": skipped,
            }

        with file_lock(self.lock_path):
            migrated_ids: list[str] = []
            for item in to_migrate:
                genesis = self._build_genesis_event(item["_path"], item["_meta"], item["_body"], max_hlc)
                self.event_log.append(self.device_id, genesis)
                max_hlc = hlc_max([max_hlc, str(genesis["hlc"])])
                migrated_ids.append(item["id"])

        reconciled = self.reconcile()
        return {
            "dry_run": False,
            "migrated": migrated_ids,
            "skipped": skipped,
            "reconcile": reconciled,
        }

    def rebuild_router(self) -> Path:
        with file_lock(self.lock_path):
            self._rebuild_router_unlocked()
        return self.router_path

    def _rebuild_router_unlocked(
        self,
        loaded: dict[str, Any] | None = None,
        sync_conflicts: list[str] | None = None,
    ) -> bool:
        """Regenerate 00_MEMORY_ROUTER.md deterministically from frontmatter + event HLC dates."""
        data = loaded if loaded is not None else self.event_log.load_all()
        by_project = data["by_project"]
        conflict_ids: list[str] = []
        date_candidates: list[str] = []
        if data.get("max_hlc"):
            d = hlc_to_date(str(data["max_hlc"]))
            if d:
                date_candidates.append(d)

        groups: dict[str, list[tuple[Path, dict[str, Any]]]] = {
            "profile": [],
            "episodic": [],
            "semantic": [],
            "procedural": [],
            "archive": [],
        }
        for path in self.iter_notes(include_archive=True):
            if path.resolve() == self.router_path.resolve():
                continue
            rel = path.relative_to(self.memory_dir)
            top = rel.parts[0] if len(rel.parts) > 1 else ""
            meta, _ = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            pid = slugify(str(meta.get("id") or path.stem))
            if pid in by_project:
                st = reduce_project_events(by_project[pid])
                if st.get("has_conflict"):
                    meta["status"] = "conflict"
                    conflict_ids.append(pid)
                if st.get("last_updated"):
                    meta["last_updated"] = st["last_updated"]
                    date_candidates.append(st["last_updated"])
                meta["updated_by"] = st.get("updated_by", meta.get("updated_by", "-"))
                meta["updated_device"] = st.get("updated_device", "-")
            elif meta.get("last_updated"):
                date_candidates.append(str(meta["last_updated"]))

            if top == TIER_DIRS["profile"]:
                groups["profile"].append((path, meta))
            elif top == TIER_DIRS["episodic"]:
                groups["episodic"].append((path, meta))
            elif top == TIER_DIRS["semantic"]:
                groups["semantic"].append((path, meta))
            elif top == TIER_DIRS["procedural"]:
                groups["procedural"].append((path, meta))
            elif top == TIER_DIRS["archive"]:
                groups["archive"].append((path, meta))

        router_date = max(date_candidates) if date_candidates else today_iso()
        sc_list = sync_conflicts if sync_conflicts is not None else [
            str(p.relative_to(self.memory_dir)) for p in self._find_sync_conflicts()
        ]

        def row(path: Path, meta: dict[str, Any]) -> str:
            rel = path.relative_to(self.memory_dir).as_posix()
            item_id = str(meta.get("id", path.stem))
            status = str(meta.get("status", "active"))
            by = str(meta.get("updated_by", "-"))
            dev = str(meta.get("updated_device", ""))
            updated = str(meta.get("last_updated", "-"))
            prov = f"{updated} (`{by}`" + (f" @ `{dev}`" if dev and dev != "-" else "") + ")"
            summary = str(meta.get("summary", "")).replace("|", "\\|").replace("\n", " ")
            if len(summary) > 110:
                summary = summary[:107] + "..."
            return f"| `[[{path.stem}]]` (`{rel}`) | `{item_id}` | {status} | {prov} | {summary} |"

        lines = [
            "---",
            'title: "AI Memory Router & Map of Content"',
            'id: "memory-router"',
            'memory_type: "router"',
            'scope: "global"',
            f"last_updated: {router_date}",
            'status: "active"',
            f"active_projects: {len(groups['episodic'])}",
            f"archived_notes: {len(groups['archive'])}",
            f"unresolved_conflicts: {len(conflict_ids)}",
            "---",
            "",
            "# AI Memory Router (Multi-Agent Hub v3.0)",
            "",
            "> **Agent Rule:** Read this compact router first. Load only the specific note relevant to your task.",
            "> Prefer the MCP tools (`memory_search`, `memory_read`, `memory_save`, `memory_resolve`) or CLI (`obsidian-mem`).",
        ]
        if conflict_ids:
            lines.extend(
                [
                    "",
                    f"> [!WARNING] **UNRESOLVED MULTI-DEVICE CONFLICT:** {', '.join(f'`{c}`' for c in sorted(conflict_ids))} — resolve before assuming state.",
                ]
            )
        if sc_list:
            lines.extend(
                [
                    "",
                    f"> [!WARNING] **QUARANTINED SYNC-CONFLICT FILES:** {', '.join(f'`{s}`' for s in sc_list)}",
                ]
            )

        lines.extend(
            [
                "",
                "## 1. User Profile",
                "| Note | ID | Status | Updated | Summary |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        lines.extend(row(p, m) for p, m in groups["profile"])
        if not groups["profile"]:
            lines.append("| *(none)* | - | - | - | - |")

        lines.extend(
            [
                "",
                "## 2. Active Projects (Episodic)",
                "| Note | ID | Status | Updated | Summary |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        lines.extend(row(p, m) for p, m in groups["episodic"])
        if not groups["episodic"]:
            lines.append("| *(none)* | - | - | - | - |")

        lines.extend(
            [
                "",
                "## 3. Semantic Knowledge",
                "| Note | ID | Status | Updated | Summary |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        lines.extend(row(p, m) for p, m in groups["semantic"])
        if not groups["semantic"]:
            lines.append("| *(none)* | - | - | - | - |")

        lines.extend(
            [
                "",
                "## 4. Procedural Workflows",
                "| Note | ID | Status | Updated | Summary |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        lines.extend(row(p, m) for p, m in groups["procedural"])
        if not groups["procedural"]:
            lines.append("| *(none)* | - | - | - | - |")

        if groups["archive"]:
            lines.extend(
                [
                    "",
                    f"## 5. Archive ({len(groups['archive'])} notes in `05_Archive/`)",
                    "Use `obsidian-mem search --include-archive <query>` or `memory_search` to recall archived items.",
                ]
            )

        return write_if_changed(self.router_path, "\n".join(lines) + "\n")

    @property
    def drafts_dir(self) -> Path:
        return self.memory_dir / DRAFTS_DIRNAME

    def _resolve_draft_path(self, draft_id: str) -> Path:
        clean = str(draft_id or "").strip()
        if not clean or "/" in clean or "\\" in clean or ".." in clean or "\x00" in clean:
            raise ValueError(f"Invalid draft identifier: {draft_id!r}")
        if not self.drafts_dir.is_dir():
            raise FileNotFoundError(f"Draft not found: {draft_id}")
        drafts_root = self.drafts_dir.resolve()
        candidates = [clean]
        if not clean.lower().endswith(".md"):
            candidates.append(f"{clean}.md")
        for name in candidates:
            cand = (self.drafts_dir / name).resolve()
            if cand.parent == drafts_root and cand.is_file():
                return cand
        for path in sorted(self.drafts_dir.glob("*.md")):
            if CONFLICT_FILENAME_TOKEN in path.name:
                continue
            raw = path.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_frontmatter(raw)
            if str(meta.get("id", "")).strip() == clean or path.stem == clean:
                resolved = path.resolve()
                if resolved.parent == drafts_root:
                    return resolved
        raise FileNotFoundError(f"Draft not found: {draft_id}")

    @staticmethod
    def _extract_draft_transcript(body: str) -> str:
        marker = "## Verbatim Transcript"
        idx = body.find(marker)
        if idx != -1:
            return body[idx + len(marker) :].strip()
        return body.strip()

    @staticmethod
    def _draft_dict_from_path(path: Path, memory_dir: Path) -> dict[str, Any]:
        raw = path.read_text(encoding="utf-8", errors="replace")
        meta, body = parse_frontmatter(raw)
        transcript = MemoryStore._extract_draft_transcript(body)
        preview = " ".join(line.strip() for line in transcript.splitlines() if line.strip() and not line.strip().startswith("#"))[:220]
        return {
            "draft_id": str(meta.get("id") or path.stem),
            "filename": path.name,
            "rel_path": path.relative_to(memory_dir).as_posix(),
            "status": str(meta.get("status", "draft")),
            "kind": str(meta.get("kind", "idea")),
            "source": str(meta.get("source", "voice-draft")),
            "audio_file": str(meta.get("audio_file", "")),
            "audio_sha256": str(meta.get("audio_sha256", "")),
            "duration_sec": float(meta.get("duration_sec") or 0.0),
            "stt_backend": str(meta.get("stt_backend", "")),
            "stt_model": str(meta.get("stt_model", "")),
            "meeting_started": str(meta.get("meeting_started", "")),
            "participants": meta.get("participants") if isinstance(meta.get("participants"), list) else [],
            "complementary_audio": str(meta.get("complementary_audio", "")),
            "estimated_gap_sec": float(meta.get("estimated_gap_sec") or 0.0),
            "created_at": str(meta.get("created_at", "")),
            "secrets_redacted": int(meta.get("secrets_redacted") or 0),
            "preview": preview,
            "body": body,
            "transcript": transcript,
            "metadata": meta,
        }

    def list_drafts(self, include_processed: bool = False) -> list[dict[str, Any]]:
        if not self.drafts_dir.is_dir():
            return []
        paths: list[Path] = [
            p for p in self.drafts_dir.glob("*.md")
            if p.is_file() and CONFLICT_FILENAME_TOKEN not in p.name
        ]
        if include_processed:
            proc_dir = self.drafts_dir / DRAFTS_PROCESSED_DIRNAME
            if proc_dir.is_dir():
                paths.extend(
                    p for p in proc_dir.glob("*.md")
                    if p.is_file() and CONFLICT_FILENAME_TOKEN not in p.name
                )
        items = [self._draft_dict_from_path(p, self.memory_dir) for p in paths]
        items.sort(key=lambda d: (d.get("created_at", ""), d.get("filename", "")), reverse=True)
        return items

    def read_draft(self, draft_id: str) -> dict[str, Any]:
        path = self._resolve_draft_path(draft_id)
        return self._draft_dict_from_path(path, self.memory_dir)

    def delete_draft(self, draft_id: str) -> dict[str, Any]:
        path = self._resolve_draft_path(draft_id)
        rel = path.relative_to(self.memory_dir).as_posix()
        path.unlink()
        return {"deleted": True, "draft_id": draft_id, "rel_path": rel}

    def promote_draft(
        self,
        draft_id: str,
        *,
        project_id: str,
        summary: str | None = None,
        current_state: str | None = None,
        device_state: str | None = None,
        decisions: list[str] | None = None,
        next_steps: list[str] | None = None,
        title: str | None = None,
        tier: str = "episodic",
        edited_text: str | None = None,
        agent: str = "voice-promote",
        client_device: str | None = None,
        via_gateway: str | None = None,
    ) -> dict[str, Any]:
        path = self._resolve_draft_path(draft_id)
        draft = self._draft_dict_from_path(path, self.memory_dir)
        raw_text = (edited_text if edited_text is not None else draft["transcript"]).strip()
        if summary and summary.strip():
            final_summary = summary.strip()
        else:
            lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            joined = " ".join(lines) if lines else f"Promoted voice draft ({draft['audio_file'] or draft['draft_id']})."
            final_summary = joined[:280] + ("..." if len(joined) > 280 else "")

        save_res = self.save(
            project_id=project_id,
            title=title,
            summary=final_summary,
            agent=agent,
            source="user",
            current_state=current_state,
            device_state=device_state,
            decisions=decisions,
            next_steps=next_steps,
            tier=tier,
            client_device=client_device,
            via_gateway=via_gateway,
        )

        meta = dict(draft["metadata"])
        meta["status"] = "promoted"
        meta["promoted_to"] = project_id
        meta["promoted_at"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body_out = draft["body"]
        if edited_text is not None and edited_text.strip():
            body_out = body_out.rstrip() + "\n\n## Reviewed Text (Promoted)\n" + edited_text.strip() + "\n"
        proc_dir = self.drafts_dir / DRAFTS_PROCESSED_DIRNAME
        proc_dir.mkdir(parents=True, exist_ok=True)
        dest = proc_dir / path.name
        if dest.exists():
            stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            dest = proc_dir / f"{path.stem}_{stamp}.md"
        atomic_write_text(dest, dump_frontmatter(meta, body_out))
        path.unlink()

        return {
            "promoted": True,
            "draft_id": draft["draft_id"],
            "archived_draft": dest.relative_to(self.memory_dir).as_posix(),
            "save_result": save_res,
        }

    def audit_wikilinks(self, include_archive: bool = False) -> list[dict[str, Any]]:
        """Detect unresolved [[wikilinks]] in memory notes without raising false positives."""
        skip_dirs = {
            ".git",
            ".obsidian",
            ".stversions",
            ".trash",
            ".stfolder",
            QUARANTINE_DIRNAME,
            EVENTS_DIRNAME,
            DRAFTS_DIRNAME,
        }
        targets: set[str] = set()
        mem_resolved = self.memory_dir.resolve()
        vault_resolved = self.vault_path.resolve()

        if self.vault_path.is_dir():
            for root, dirnames, filenames in os.walk(self.vault_path):
                dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                root_path = Path(root)
                for fname in filenames:
                    if CONFLICT_FILENAME_TOKEN in fname or ".syncthing." in fname:
                        continue
                    fpath = root_path / fname
                    f_resolved = fpath.resolve()
                    try:
                        rel_v = f_resolved.relative_to(vault_resolved).as_posix()
                    except ValueError:
                        continue
                    targets.add(rel_v.lower())
                    targets.add(fname.lower())
                    if fpath.suffix.lower() == ".md":
                        targets.add(rel_v[:-3].lower())
                        targets.add(fpath.stem.lower())
                    if f_resolved.is_relative_to(mem_resolved):
                        rel_m = f_resolved.relative_to(mem_resolved).as_posix()
                        targets.add(rel_m.lower())
                        if fpath.suffix.lower() == ".md":
                            targets.add(rel_m[:-3].lower())
                    if fpath.suffix.lower() == ".md":
                        try:
                            head_txt = fpath.read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            continue
                        meta, _ = parse_frontmatter(head_txt)
                        for akey in ("aliases", "alias"):
                            aval = meta.get(akey)
                            if isinstance(aval, list):
                                for item in aval:
                                    s = str(item).strip().lower()
                                    if s:
                                        targets.add(s)
                            elif isinstance(aval, str) and aval.strip():
                                targets.add(aval.strip().lower())

        dead: list[dict[str, Any]] = []
        inline_code_re = re.compile(r"`[^`\n]*`")
        wikilink_re = re.compile(r"!?\[\[([^\]\n]+)\]\]")

        for note in self.iter_notes(include_archive=include_archive):
            rel = note.relative_to(self.memory_dir).as_posix()
            raw = note.read_text(encoding="utf-8", errors="replace")
            in_fence = False
            fence_char = ""
            for line_no, line in enumerate(raw.splitlines(), start=1):
                stripped = line.lstrip()
                if stripped.startswith("```") or stripped.startswith("~~~"):
                    marker = stripped[:3]
                    if not in_fence:
                        in_fence = True
                        fence_char = marker[0]
                    elif marker[0] == fence_char:
                        in_fence = False
                        fence_char = ""
                    continue
                if in_fence:
                    continue
                clean_line = inline_code_re.sub("", line)
                for match in wikilink_re.finditer(clean_line):
                    inner = match.group(1).replace("\\|", "|")
                    target = inner.split("|", 1)[0].split("#", 1)[0].strip()
                    while target.startswith("./") or target.startswith("/"):
                        target = target[2:] if target.startswith("./") else target[1:]
                    target = target.strip()
                    if not target:
                        continue
                    if "..." in target:
                        continue
                    if target.startswith("<") and target.endswith(">"):
                        continue
                    low = target.lower()
                    if low.startswith("http://") or low.startswith("https://"):
                        continue
                    alt = low[:-3] if low.endswith(".md") else low
                    if low not in targets and alt not in targets:
                        dead.append(
                            {
                                "file": rel,
                                "line": line_no,
                                "target": target,
                                "raw": match.group(0),
                            }
                        )
        return dead

    def doctor(self, include_archive: bool = False) -> dict[str, Any]:
        issues: list[str] = []
        if not self.vault_path.is_dir():
            issues.append(f"Vault directory missing: {self.vault_path}")
        if not self.memory_dir.is_dir():
            issues.append(f"Memory directory missing: {self.memory_dir}")
        if not self.router_path.exists():
            issues.append(f"Router missing: {self.router_path}")

        loaded = self.event_log.load_all()
        for cl in loaded["corrupt_lines"]:
            issues.append(f"Corrupt JSONL line in {cl['path']}:{cl['line_no']} ({cl['error']})")

        unresolved_conflicts: list[str] = []
        for pid, evts in sorted(loaded["by_project"].items()):
            st = reduce_project_events(evts)
            if st.get("has_conflict"):
                unresolved_conflicts.append(pid)
                issues.append(f"Unresolved multi-device conflict in '{pid}' ({len(st['conflicts'])} branches)")

        sync_conflicts = [str(p.relative_to(self.memory_dir)) for p in self._find_sync_conflicts()]
        for sc in sync_conflicts:
            issues.append(f"Quarantined sync-conflict file requires review: {sc}")

        seen_ids: dict[str, str] = {}
        windows_paths: list[str] = []
        missing_frontmatter: list[str] = []
        for path in self.iter_notes(include_archive=True):
            rel = str(path.relative_to(self.memory_dir))
            raw = path.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_frontmatter(raw)
            if not meta:
                missing_frontmatter.append(rel)
            item_id = str(meta.get("id", "")).strip()
            if item_id:
                if item_id in seen_ids:
                    issues.append(f"Duplicate id '{item_id}' in {seen_ids[item_id]} and {rel}")
                seen_ids[item_id] = rel
            if re.search(r"[A-Za-z]:\\\\Users\\\\", raw) or re.search(r"[A-Za-z]:\\Users\\", raw):
                windows_paths.append(rel)

        dead_wikilinks = self.audit_wikilinks(include_archive=include_archive)
        pending_voice_drafts = len(self.list_drafts())

        return {
            "ok": not issues,
            "vault_path": str(self.vault_path),
            "memory_dir": str(self.memory_dir),
            "device_identity": self.identity,
            "issues": issues,
            "unresolved_conflicts": unresolved_conflicts,
            "sync_conflicts": sync_conflicts,
            "corrupt_event_lines": loaded["corrupt_lines"],
            "missing_frontmatter": missing_frontmatter,
            "hardcoded_windows_paths": windows_paths,
            "dead_wikilinks": dead_wikilinks,
            "pending_voice_drafts": pending_voice_drafts,
        }

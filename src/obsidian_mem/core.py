"""Core Markdown memory store with YAML frontmatter, atomic writes, locking, and FTS5 search."""

from __future__ import annotations

import contextlib
import datetime as _dt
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


TIER_DIRS = {
    "profile": "01_User_Profile",
    "episodic": "02_Projects_Episodic",
    "semantic": "03_Knowledge_Semantic",
    "procedural": "04_Workflows_Procedural",
    "archive": "05_Archive",
    "templates": "templates",
}

CONFIG_DIR = Path.home() / ".config" / "obsidian-agent-memory"
CONFIG_FILE = CONFIG_DIR / "config.json"
CACHE_DIR = Path.home() / ".cache" / "obsidian-agent-memory"
INDEX_FILE = CACHE_DIR / "index.sqlite3"

CURRENT_STATE_HEADER = "## Current State & Active Decisions"
SESSION_LOG_HEADER = "## Session History"


def today_iso() -> str:
    return _dt.date.today().isoformat()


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


def load_config() -> dict[str, Any]:
    if not CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(CONFIG_FILE, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")


def resolve_memory_dir(
    vault_path: str | Path | None = None,
    memory_subdir: str | None = None,
) -> tuple[Path, Path]:
    """Return (vault_root, memory_dir) with backward compatibility for Atlas/AI_Memory."""
    env_vault = os.environ.get("OBSIDIAN_VAULT_PATH")
    env_mem = os.environ.get("OBSIDIAN_MEMORY_DIR")
    cfg = load_config()

    if vault_path is not None:
        vault = Path(vault_path).expanduser().resolve()
    elif env_mem:
        mem = Path(env_mem).expanduser().resolve()
        return mem.parent, mem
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
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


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
        return val[1:-1]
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
    if "\n" in text or ":" in text or '"' in text or text.startswith("[") or text.startswith("#"):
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


class MemoryStore:
    """Thread/process-safe Markdown memory store backed by an optional SQLite FTS5 index."""

    def __init__(self, vault_path: str | Path | None = None, memory_subdir: str | None = None):
        self.vault_path, self.memory_dir = resolve_memory_dir(vault_path, memory_subdir)
        self.lock_path = self.memory_dir / ".obsidian-mem.lock"
        self.router_path = self.memory_dir / "00_MEMORY_ROUTER.md"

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
        }

    def iter_notes(self, include_archive: bool = True) -> list[Path]:
        if not self.memory_dir.is_dir():
            return []
        notes: list[Path] = []
        for path in sorted(self.memory_dir.rglob("*.md")):
            rel = path.relative_to(self.memory_dir)
            if rel.parts[0] == "templates":
                continue
            if not include_archive and rel.parts[0] == TIER_DIRS["archive"]:
                continue
            notes.append(path)
        return notes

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
                meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
            except OSError:
                continue
            if str(meta.get("id", "")).lower() == needle_lower:
                return path
        return None

    def read(self, identifier: str) -> dict[str, Any]:
        path = self._find_by_id_or_name(identifier)
        if not path:
            raise FileNotFoundError(f"Memory note not found: {identifier}")
        raw = path.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw)
        return {
            "path": str(path),
            "relative_path": str(path.relative_to(self.memory_dir)),
            "metadata": meta,
            "body": body,
            "content": raw,
        }

    def read_router(self) -> str:
        if not self.router_path.exists():
            with file_lock(self.lock_path):
                self.rebuild_router()
        return self.router_path.read_text(encoding="utf-8")

    def status(self) -> dict[str, Any]:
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
        return {
            "vault_path": str(self.vault_path),
            "memory_dir": str(self.memory_dir),
            "exists": self.memory_dir.is_dir(),
            "router_exists": self.router_path.exists(),
            "active_projects": active_projects,
            "archived_notes": archived_projects,
            "counts": counts,
            "index_path": str(INDEX_FILE),
        }

    def _connect_index(self) -> sqlite3.Connection:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(INDEX_FILE))
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                rel_path UNINDEXED,
                note_id,
                title,
                memory_type,
                tags,
                summary,
                body,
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
                sha256 TEXT
            )
            """
        )
        return conn

    def _vault_key(self) -> str:
        return hashlib.sha256(str(self.memory_dir).encode("utf-8")).hexdigest()[:16]

    def reindex(self) -> int:
        vkey = self._vault_key()
        with self._connect_index() as conn:
            conn.execute("DELETE FROM memory_fts")
            conn.execute("DELETE FROM memory_meta WHERE vault_key = ?", (vkey,))
            count = 0
            for path in self.iter_notes(include_archive=True):
                if path.resolve() == self.router_path.resolve():
                    continue
                rel = str(path.relative_to(self.memory_dir))
                raw = path.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                tags = meta.get("tags", [])
                tags_str = " ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags)
                conn.execute(
                    "INSERT INTO memory_fts (rel_path, note_id, title, memory_type, tags, summary, body) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        rel,
                        str(meta.get("id", path.stem)),
                        str(meta.get("title", path.stem)),
                        str(meta.get("memory_type", "")),
                        tags_str,
                        str(meta.get("summary", "")),
                        body,
                    ),
                )
                stat = path.stat()
                digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
                conn.execute(
                    "INSERT OR REPLACE INTO memory_meta (rel_path, vault_key, mtime_ns, sha256) "
                    "VALUES (?, ?, ?, ?)",
                    (rel, vkey, stat.st_mtime_ns, digest),
                )
                count += 1
            conn.commit()
        return count

    def search(self, query: str, limit: int = 8, include_archive: bool = False) -> list[dict[str, Any]]:
        tokens = re.findall(r"[\w-]+", query.strip(), flags=re.UNICODE)
        if not tokens:
            return []
        self.reindex()
        fts_query = " OR ".join(f'"{t}"*' for t in tokens)
        results: list[dict[str, Any]] = []
        with self._connect_index() as conn:
            rows = conn.execute(
                """
                SELECT rel_path, note_id, title, memory_type, summary,
                       snippet(memory_fts, 6, '[', ']', '...', 24) AS excerpt,
                       bm25(memory_fts) AS rank
                FROM memory_fts
                WHERE memory_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (fts_query, max(limit * 3, limit)),
            ).fetchall()
        for rel_path, note_id, title, mem_type, summary, excerpt, rank in rows:
            if not include_archive and rel_path.startswith(TIER_DIRS["archive"] + os.sep):
                continue
            results.append(
                {
                    "relative_path": rel_path,
                    "id": note_id,
                    "title": title,
                    "memory_type": mem_type,
                    "summary": summary,
                    "excerpt": excerpt,
                    "score": round(-float(rank), 4),
                }
            )
            if len(results) >= limit:
                break
        return results

    def save(
        self,
        *,
        project_id: str,
        title: str | None = None,
        summary: str,
        agent: str = "unknown-agent",
        decisions: list[str] | None = None,
        next_steps: list[str] | None = None,
        files_changed: list[str] | None = None,
        current_state: str | None = None,
        supersedes: list[str] | None = None,
        status: str = "active",
        tier: str = "episodic",
        tags: list[str] | None = None,
        related_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Mem0-style ADD/UPDATE/NOOP write with provenance, current state snapshot, and locking."""
        _ensure_tier_dirs(self.memory_dir)
        norm_id = slugify(project_id)
        decisions = [d.strip() for d in (decisions or []) if d.strip()]
        next_steps = [n.strip() for n in (next_steps or []) if n.strip()]
        files_changed = [f.strip() for f in (files_changed or []) if f.strip()]
        supersedes = [s.strip() for s in (supersedes or []) if s.strip()]
        now = today_iso()

        with file_lock(self.lock_path):
            existing = self._find_by_id_or_name(norm_id)
            if existing is None:
                folder = self.memory_dir / TIER_DIRS.get(tier, TIER_DIRS["episodic"])
                prefix = "Project_" if tier == "episodic" else ""
                path = folder / safe_filename(title or norm_id, prefix=prefix)
                meta: dict[str, Any] = {
                    "title": title or project_id,
                    "id": norm_id,
                    "memory_type": tier,
                    "scope": f"project/{norm_id}",
                    "tags": tags or ["ai-memory", tier],
                    "status": status,
                    "last_updated": now,
                    "updated_by": agent,
                    "summary": summary.strip(),
                    "related_files": related_files or [],
                }
                if supersedes:
                    meta["supersedes"] = supersedes
                body = self._build_initial_body(
                    title=meta["title"],
                    summary=summary.strip(),
                    agent=agent,
                    now=now,
                    current_state=current_state,
                    decisions=decisions,
                    next_steps=next_steps,
                    files_changed=files_changed,
                    supersedes=supersedes,
                )
                atomic_write_text(path, dump_frontmatter(meta, body))
                action = "ADD"
            else:
                path = existing
                raw = path.read_text(encoding="utf-8")
                meta, body = parse_frontmatter(raw)
                no_substantive_change = (
                    meta.get("summary") == summary.strip()
                    and not decisions
                    and not next_steps
                    and not files_changed
                    and not current_state
                    and not supersedes
                    and meta.get("status") == status
                )
                if no_substantive_change:
                    return {
                        "action": "NOOP",
                        "id": meta.get("id", norm_id),
                        "relative_path": str(path.relative_to(self.memory_dir)),
                        "updated_by": agent,
                    }
                meta["last_updated"] = now
                meta["updated_by"] = agent
                meta["status"] = status
                meta["summary"] = summary.strip()
                if title:
                    meta["title"] = title
                if tags:
                    existing_tags = meta.get("tags", [])
                    if not isinstance(existing_tags, list):
                        existing_tags = [str(existing_tags)]
                    for t in tags:
                        if t not in existing_tags:
                            existing_tags.append(t)
                    meta["tags"] = existing_tags
                if related_files:
                    existing_rel = meta.get("related_files", [])
                    if not isinstance(existing_rel, list):
                        existing_rel = [str(existing_rel)]
                    for rf in related_files:
                        if rf not in existing_rel:
                            existing_rel.append(rf)
                    meta["related_files"] = existing_rel
                if supersedes:
                    existing_sup = meta.get("supersedes", [])
                    if not isinstance(existing_sup, list):
                        existing_sup = [str(existing_sup)]
                    for sp in supersedes:
                        if sp not in existing_sup:
                            existing_sup.append(sp)
                    meta["supersedes"] = existing_sup

                body = self._merge_body(
                    body=body,
                    summary=summary.strip(),
                    agent=agent,
                    now=now,
                    current_state=current_state,
                    decisions=decisions,
                    next_steps=next_steps,
                    files_changed=files_changed,
                    supersedes=supersedes,
                )
                atomic_write_text(path, dump_frontmatter(meta, body))
                action = "UPDATE"

            self.rebuild_router()
            self.reindex()
            return {
                "action": action,
                "id": meta.get("id", norm_id),
                "path": str(path),
                "relative_path": str(path.relative_to(self.memory_dir)),
                "updated_by": agent,
                "last_updated": now,
            }

    def _build_initial_body(
        self,
        *,
        title: str,
        summary: str,
        agent: str,
        now: str,
        current_state: str | None,
        decisions: list[str],
        next_steps: list[str],
        files_changed: list[str],
        supersedes: list[str],
    ) -> str:
        state_lines = [current_state.strip() if current_state else summary]
        if decisions:
            state_lines.append("")
            state_lines.append("### Active Decisions")
            state_lines.extend(f"- {d}" for d in decisions)
        if next_steps:
            state_lines.append("")
            state_lines.append("### Next Steps")
            state_lines.extend(f"- [ ] {n}" for n in next_steps)

        log_lines = [f"### {now} (`agent:{agent}`)"]
        log_lines.append(f"- **Summary:** {summary}")
        if decisions:
            log_lines.append("- **Decisions:** " + "; ".join(decisions))
        if supersedes:
            log_lines.append("- **Supersedes:** " + "; ".join(supersedes))
        if files_changed:
            log_lines.append("- **Files:** " + ", ".join(f"`{f}`" for f in files_changed))
        if next_steps:
            log_lines.append("- **Next:** " + "; ".join(next_steps))

        return (
            f"# {title}\n\n"
            f"{CURRENT_STATE_HEADER}\n\n"
            + "\n".join(state_lines)
            + f"\n\n---\n\n{SESSION_LOG_HEADER}\n\n"
            + "\n".join(log_lines)
            + "\n"
        )

    def _merge_body(
        self,
        *,
        body: str,
        summary: str,
        agent: str,
        now: str,
        current_state: str | None,
        decisions: list[str],
        next_steps: list[str],
        files_changed: list[str],
        supersedes: list[str],
    ) -> str:
        state_block_lines = [current_state.strip() if current_state else summary]
        if decisions:
            state_block_lines.append("")
            state_block_lines.append("### Active Decisions")
            state_block_lines.extend(f"- {d}" for d in decisions)
        if next_steps:
            state_block_lines.append("")
            state_block_lines.append("### Next Steps")
            state_block_lines.extend(f"- [ ] {n}" for n in next_steps)
        state_block = f"{CURRENT_STATE_HEADER}\n\n" + "\n".join(state_block_lines) + "\n"

        if CURRENT_STATE_HEADER in body:
            pattern = re.compile(
                re.escape(CURRENT_STATE_HEADER) + r".*?(?=\n---\n|\n" + re.escape(SESSION_LOG_HEADER) + r"|\Z)",
                re.DOTALL,
            )
            body = pattern.sub(state_block.rstrip(), body, count=1)
        else:
            body = state_block + "\n---\n\n" + body.lstrip("\n")

        log_entry = [f"### {now} (`agent:{agent}`)"]
        log_entry.append(f"- **Summary:** {summary}")
        if decisions:
            log_entry.append("- **Decisions:** " + "; ".join(decisions))
        if supersedes:
            log_entry.append("- **Supersedes:** " + "; ".join(supersedes))
        if files_changed:
            log_entry.append("- **Files:** " + ", ".join(f"`{f}`" for f in files_changed))
        if next_steps:
            log_entry.append("- **Next:** " + "; ".join(next_steps))
        entry_text = "\n".join(log_entry)

        if SESSION_LOG_HEADER not in body:
            body = body.rstrip() + f"\n\n---\n\n{SESSION_LOG_HEADER}\n\n{entry_text}\n"
        else:
            body = body.rstrip() + f"\n\n{entry_text}\n"
        return body

    def archive(self, identifier: str, reason: str = "completed") -> dict[str, Any]:
        """Move a note to 05_Archive/ so the active router stays compact."""
        with file_lock(self.lock_path):
            path = self._find_by_id_or_name(identifier)
            if not path:
                raise FileNotFoundError(f"Memory note not found: {identifier}")
            archive_dir = self.memory_dir / TIER_DIRS["archive"]
            archive_dir.mkdir(parents=True, exist_ok=True)
            dst = archive_dir / path.name
            if dst.resolve() == path.resolve():
                return {"action": "NOOP", "relative_path": str(path.relative_to(self.memory_dir))}
            meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
            meta["status"] = "archived"
            meta["archived_at"] = today_iso()
            meta["archive_reason"] = reason
            atomic_write_text(dst, dump_frontmatter(meta, body))
            path.unlink()
            self.rebuild_router()
            self.reindex()
            return {
                "action": "ARCHIVE",
                "id": meta.get("id", path.stem),
                "relative_path": str(dst.relative_to(self.memory_dir)),
            }

    def rebuild_router(self) -> Path:
        """Regenerate 00_MEMORY_ROUTER.md deterministically from YAML frontmatter."""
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
            meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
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

        def row(path: Path, meta: dict[str, Any]) -> str:
            rel = path.relative_to(self.memory_dir).as_posix()
            item_id = str(meta.get("id", path.stem))
            status = str(meta.get("status", "active"))
            by = str(meta.get("updated_by", "-"))
            updated = str(meta.get("last_updated", "-"))
            summary = str(meta.get("summary", "")).replace("|", "\\|").replace("\n", " ")
            if len(summary) > 110:
                summary = summary[:107] + "..."
            return f"| `[[{path.stem}]]` (`{rel}`) | `{item_id}` | {status} | {updated} (`{by}`) | {summary} |"

        lines = [
            "---",
            'title: "AI Memory Router & Map of Content"',
            'id: "memory-router"',
            'memory_type: "router"',
            'scope: "global"',
            f"last_updated: {today_iso()}",
            'status: "active"',
            f'active_projects: {len(groups["episodic"])}',
            f'archived_notes: {len(groups["archive"])}',
            "---",
            "",
            "# AI Memory Router (Multi-Agent Hub)",
            "",
            "> **Agent Rule:** Read this compact router first. Load only the specific note relevant to your task.",
            "> Prefer the MCP tools (`memory_search`, `memory_read`, `memory_save`) or CLI (`obsidian-mem`).",
            "",
            "## 1. User Profile",
            "| Note | ID | Status | Updated | Summary |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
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

        atomic_write_text(self.router_path, "\n".join(lines) + "\n")
        return self.router_path

    def doctor(self) -> dict[str, Any]:
        issues: list[str] = []
        if not self.vault_path.is_dir():
            issues.append(f"Vault directory missing: {self.vault_path}")
        if not self.memory_dir.is_dir():
            issues.append(f"Memory directory missing: {self.memory_dir}")
        if not self.router_path.exists():
            issues.append(f"Router missing: {self.router_path}")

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

        return {
            "ok": not issues,
            "vault_path": str(self.vault_path),
            "memory_dir": str(self.memory_dir),
            "issues": issues,
            "missing_frontmatter": missing_frontmatter,
            "hardcoded_windows_paths": windows_paths,
        }

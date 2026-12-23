"""Single-writer monthly JSONL event log, causal DAG, and bi-temporal CRDT reducer."""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import secrets
import tempfile
from pathlib import Path
from typing import Any

from .device import hlc_max, hlc_month, hlc_to_date, hlc_to_iso_utc, parse_hlc


EVENTS_DIRNAME = "_events"
REQUIRED_KEYS = ("event_id", "hlc", "project_id", "op")


def _atomic_write_text(path: Path, content: str) -> None:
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
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _norm_text(value: str) -> str:
    return " ".join(str(value).strip().lower().split())


def compute_edit_fingerprint(project_id: str, parents: list[str], payload: dict[str, Any]) -> str:
    """Deterministic fingerprint for coalescing dual-detected markdown-direct edits."""
    canonical = {
        "project_id": project_id,
        "parents": sorted(set(parents)),
        "current_state": payload.get("current_state"),
        "decisions_add": payload.get("decisions_add") or [],
        "supersedes": payload.get("supersedes") or [],
        "next_steps_add": payload.get("next_steps_add") or [],
        "completed_steps": payload.get("completed_steps") or [],
        "device_state_target": payload.get("device_state_target"),
        "device_state": payload.get("device_state"),
        "status": payload.get("status"),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def make_event_id(hlc: str, origin: str, project_id: str, edit_fingerprint: str | None = None) -> str:
    wall_ms, logical, dev = parse_hlc(hlc)
    tag = (dev or "md")[:12]
    if edit_fingerprint:
        suffix = edit_fingerprint[:8]
    else:
        suffix = secrets.token_hex(3)
    return f"evt_{wall_ms}_{logical:04x}_{tag}_{suffix}"


def normalize_source(source: str | None, op: str = "UPSERT") -> str:
    if op == "HUMAN_EDIT":
        return "human-obsidian"
    raw = str(source or "tool").strip().lower()
    if raw == "web":
        return "external"
    if raw in ("user", "tool", "human-obsidian", "external"):
        return raw
    raise ValueError(f"Invalid source '{source}'. Expected one of: user, tool, human-obsidian, external, web.")


def _event_provenance_label(evt: dict[str, Any]) -> str:
    if evt.get("origin") == "markdown-direct":
        det = evt.get("detected_by") or "unknown"
        return f"origin:markdown-direct (detected_by:{det})"
    dev = evt.get("device_id") or "unknown-device"
    via = evt.get("via_gateway")
    base = f"device:{dev}"
    return f"{base} via gateway:{via}" if via else base


class EventLog:
    """Append-only single-writer monthly JSONL event log under <memory_dir>/_events/<writer>/."""

    def __init__(self, memory_dir: Path):
        self.memory_dir = memory_dir
        self.events_root = memory_dir / EVENTS_DIRNAME

    def shard_path(self, writer_device_id: str, hlc: str) -> Path:
        month = hlc_month(hlc)
        return self.events_root / writer_device_id / f"{month}.jsonl"

    def append(self, writer_device_id: str, event: dict[str, Any]) -> Path:
        """Append one immutable event strictly to the local writer's own monthly shard."""
        path = self.shard_path(writer_device_id, str(event["hlc"]))
        line = json.dumps(event, sort_keys=True, ensure_ascii=False)
        existing = ""
        if path.exists():
            existing = path.read_text(encoding="utf-8", errors="replace")
            if existing and not existing.endswith("\n"):
                existing += "\n"
        _atomic_write_text(path, existing + line + "\n")
        return path

    def load_all(self) -> dict[str, Any]:
        """Load all JSONL shards defensively; corrupt/truncated lines never crash the engine."""
        events: list[dict[str, Any]] = []
        by_project: dict[str, list[dict[str, Any]]] = {}
        corrupt_lines: list[dict[str, Any]] = []
        known_devices: set[str] = set()
        seen_ids: set[str] = set()

        if not self.events_root.is_dir():
            return {
                "events": [],
                "by_project": {},
                "corrupt_lines": [],
                "known_devices": [],
                "max_hlc": "",
            }

        all_hlcs: list[str] = []
        for dev_dir in sorted(p for p in self.events_root.iterdir() if p.is_dir()):
            if dev_dir.name.startswith("."):
                continue
            known_devices.add(dev_dir.name)
            for shard in sorted(dev_dir.glob("*.jsonl")):
                try:
                    raw_lines = shard.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError as exc:
                    corrupt_lines.append({"path": str(shard), "line_no": 0, "error": str(exc)})
                    continue
                for line_no, raw in enumerate(raw_lines, start=1):
                    text = raw.strip()
                    if not text:
                        continue
                    try:
                        evt = json.loads(text)
                    except json.JSONDecodeError as exc:
                        corrupt_lines.append(
                            {"path": str(shard.relative_to(self.memory_dir)), "line_no": line_no, "error": str(exc)}
                        )
                        continue
                    if not isinstance(evt, dict) or any(k not in evt for k in REQUIRED_KEYS):
                        corrupt_lines.append(
                            {
                                "path": str(shard.relative_to(self.memory_dir)),
                                "line_no": line_no,
                                "error": "missing required event keys",
                            }
                        )
                        continue
                    eid = str(evt["event_id"])
                    if eid in seen_ids:
                        continue
                    seen_ids.add(eid)
                    evt.setdefault("origin", "engine")
                    evt.setdefault("parents", [])
                    if evt.get("device_id"):
                        known_devices.add(str(evt["device_id"]))
                    if evt.get("detected_by"):
                        known_devices.add(str(evt["detected_by"]))
                    all_hlcs.append(str(evt["hlc"]))
                    events.append(evt)
                    pid = str(evt["project_id"])
                    by_project.setdefault(pid, []).append(evt)

        return {
            "events": events,
            "by_project": by_project,
            "corrupt_lines": corrupt_lines,
            "known_devices": sorted(known_devices),
            "max_hlc": hlc_max(all_hlcs),
        }


def _coalesce_markdown_direct(raw_events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Coalesce dual-detected markdown-direct edits sharing (project_id, parents, edit_fingerprint)."""
    groups: dict[tuple[str, tuple[str, ...], str], list[dict[str, Any]]] = {}
    passthrough: list[dict[str, Any]] = []

    for evt in raw_events:
        if evt.get("origin") == "markdown-direct" and evt.get("op") == "HUMAN_EDIT" and evt.get("edit_fingerprint"):
            key = (
                str(evt["project_id"]),
                tuple(sorted(str(p) for p in (evt.get("parents") or []))),
                str(evt["edit_fingerprint"]),
            )
            groups.setdefault(key, []).append(evt)
        else:
            passthrough.append(dict(evt))

    alias_map: dict[str, str] = {}
    detected_by_map: dict[str, list[str]] = {}
    coalesced: list[dict[str, Any]] = list(passthrough)

    for grp in groups.values():
        grp_sorted = sorted(grp, key=lambda e: (parse_hlc(str(e["hlc"])), str(e["event_id"])))
        canonical = dict(grp_sorted[0])
        canon_id = str(canonical["event_id"])
        detectors: list[str] = []
        for item in grp_sorted:
            alias_map[str(item["event_id"])] = canon_id
            det = str(item.get("detected_by") or "").strip()
            if det and det not in detectors:
                detectors.append(det)
        detected_by_map[canon_id] = sorted(detectors)
        if detectors:
            canonical["detected_by_all"] = sorted(detectors)
        coalesced.append(canonical)

    # Remap parent references pointing to coalesced aliases
    normalized: list[dict[str, Any]] = []
    for evt in coalesced:
        parents = []
        seen_p: set[str] = set()
        for p in evt.get("parents") or []:
            mapped = alias_map.get(str(p), str(p))
            if mapped != evt["event_id"] and mapped not in seen_p:
                seen_p.add(mapped)
                parents.append(mapped)
        evt = dict(evt)
        evt["parents"] = parents
        normalized.append(evt)

    return normalized, detected_by_map


def _topological_sort(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {str(e["event_id"]): e for e in events}
    in_degree: dict[str, int] = {eid: 0 for eid in by_id}
    children: dict[str, list[str]] = {eid: [] for eid in by_id}

    for eid, evt in by_id.items():
        for p in evt.get("parents") or []:
            p_str = str(p)
            if p_str in by_id and p_str != eid:
                in_degree[eid] += 1
                children[p_str].append(eid)

    heap: list[tuple[tuple[int, int, str], str]] = []
    for eid, deg in in_degree.items():
        if deg == 0:
            heapq.heappush(heap, (parse_hlc(str(by_id[eid]["hlc"])), eid))

    ordered: list[dict[str, Any]] = []
    while heap:
        _, eid = heapq.heappop(heap)
        ordered.append(by_id[eid])
        for child_id in children[eid]:
            in_degree[child_id] -= 1
            if in_degree[child_id] == 0:
                heapq.heappush(heap, (parse_hlc(str(by_id[child_id]["hlc"])), child_id))

    # Defensive fallback if a synthetic cycle ever appeared
    if len(ordered) < len(by_id):
        placed = {str(e["event_id"]) for e in ordered}
        rest = [e for eid, e in by_id.items() if eid not in placed]
        rest.sort(key=lambda e: (parse_hlc(str(e["hlc"])), str(e["event_id"])))
        ordered.extend(rest)

    return ordered


def _match_item_index(items: list[dict[str, Any]], needle: str) -> int | None:
    target = _norm_text(needle)
    if not target:
        return None
    for idx, item in enumerate(items):
        if _norm_text(item["text"]) == target:
            return idx
    if len(target) >= 4:
        matches = [idx for idx, item in enumerate(items) if target in _norm_text(item["text"])]
        if len(matches) == 1:
            return matches[0]
    return None


def _is_global_state_event(evt: dict[str, Any]) -> bool:
    op = str(evt.get("op", ""))
    src = normalize_source(evt.get("source"), op=op)
    if src == "external":
        return False
    if op in ("RESOLVE", "ARCHIVE", "CHECKPOINT"):
        return True
    if evt.get("current_state") is not None:
        return True
    return False


def reduce_project_events(raw_events: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically reduce a project's causal event DAG into convergent state."""
    if not raw_events:
        return {}

    # Deduplicate by event_id
    dedup: dict[str, dict[str, Any]] = {}
    for e in raw_events:
        eid = str(e["event_id"])
        if eid not in dedup:
            dedup[eid] = e

    events, _ = _coalesce_markdown_direct(list(dedup.values()))
    ordered = _topological_sort(events)
    by_id = {str(e["event_id"]): e for e in ordered}

    # Build transitive ancestor sets
    ancestors: dict[str, set[str]] = {}
    for evt in ordered:
        eid = str(evt["event_id"])
        anc: set[str] = set()
        for p in evt.get("parents") or []:
            p_str = str(p)
            if p_str in by_id:
                anc.add(p_str)
                anc.update(ancestors.get(p_str, set()))
        ancestors[eid] = anc

    # Compute unmerged DAG heads
    referenced_parents: set[str] = set()
    for evt in ordered:
        for p in evt.get("parents") or []:
            p_str = str(p)
            if p_str in by_id:
                referenced_parents.add(p_str)
    heads = sorted(
        [eid for eid in by_id if eid not in referenced_parents],
        key=lambda eid: (parse_hlc(str(by_id[eid]["hlc"])), eid),
    )

    # Reduced metadata & OR-Sets
    project_id = str(ordered[0]["project_id"])
    tier = "episodic"
    title = project_id
    canonical_filename = ""
    status = "active"
    summary = ""
    tags: list[str] = []
    related_files: list[str] = []
    archive_reason = ""

    active_decisions: list[dict[str, Any]] = []
    superseded_decisions: list[dict[str, Any]] = []
    open_steps: list[dict[str, Any]] = []
    device_states: dict[str, dict[str, Any]] = {}
    unverified_notes: list[dict[str, Any]] = []
    event_log_entries: list[dict[str, Any]] = []

    def _add_unique_str(lst: list[str], val: str) -> None:
        clean = str(val).strip()
        if clean and clean not in lst:
            lst.append(clean)

    # Earliest HLC event carrying filename_hint or title determines canonical filename
    for evt in sorted(ordered, key=lambda e: (parse_hlc(str(e["hlc"])), str(e["event_id"]))):
        if evt.get("filename_hint"):
            canonical_filename = str(evt["filename_hint"])
            break

    max_hlc = ""
    latest_event: dict[str, Any] = ordered[-1]

    for evt in ordered:
        hlc = str(evt["hlc"])
        ts = str(evt.get("ts") or hlc_to_iso_utc(hlc))
        eid = str(evt["event_id"])
        op = str(evt.get("op", "UPSERT"))
        origin = str(evt.get("origin", "engine"))
        source = normalize_source(evt.get("source"), op=op)
        dev_id = evt.get("device_id")
        det_by = evt.get("detected_by")

        if parse_hlc(hlc) >= parse_hlc(max_hlc):
            max_hlc = hlc
            latest_event = evt

        if evt.get("tier"):
            tier = str(evt["tier"])
        if evt.get("title"):
            title = str(evt["title"]).strip()
        if source != "external" and evt.get("summary") is not None and str(evt.get("summary")).strip():
            summary = str(evt["summary"]).strip()
        elif not summary and evt.get("summary") is not None and str(evt.get("summary")).strip():
            summary = str(evt["summary"]).strip()
        if op == "ARCHIVE" and evt.get("archive_reason"):
            archive_reason = str(evt["archive_reason"])

        for t in evt.get("tags_add") or []:
            _add_unique_str(tags, str(t))
        for rf in evt.get("related_files_add") or []:
            _add_unique_str(related_files, str(rf))

        if op == "CHECKPOINT":
            snap = evt.get("checkpoint") or {}
            if snap.get("canonical_filename") and not canonical_filename:
                canonical_filename = str(snap["canonical_filename"])
            for d in snap.get("active_decisions") or []:
                norm = _norm_text(d["text"])
                if not any(_norm_text(x["text"]) == norm for x in active_decisions):
                    active_decisions.append(dict(d))
            for s in snap.get("superseded_decisions") or []:
                norm = _norm_text(s["text"])
                if not any(_norm_text(x["text"]) == norm for x in superseded_decisions):
                    superseded_decisions.append(dict(s))
            for st in snap.get("open_steps") or []:
                norm = _norm_text(st["text"])
                if not any(_norm_text(x["text"]) == norm for x in open_steps):
                    open_steps.append(dict(st))
            for ds_id, ds_val in (snap.get("device_states") or {}).items():
                prev_ds = device_states.get(ds_id)
                if prev_ds is None or parse_hlc(str(ds_val.get("hlc", ""))) >= parse_hlc(str(prev_ds["hlc"])):
                    device_states[ds_id] = dict(ds_val)
            for uv in snap.get("unverified_notes") or []:
                norm = _norm_text(uv.get("text", ""))
                if norm and not any(_norm_text(x.get("text", "")) == norm for x in unverified_notes):
                    unverified_notes.append(dict(uv))
            continue

        # Hard Trust Gate: untrusted external/web claims never mutate active decisions or global state
        if source == "external":
            claim_texts: list[str] = []
            if evt.get("current_state"):
                claim_texts.append(str(evt["current_state"]).strip())
            for dec_text in evt.get("decisions_add") or []:
                if str(dec_text).strip():
                    claim_texts.append(str(dec_text).strip())
            if not claim_texts and evt.get("summary"):
                claim_texts.append(str(evt["summary"]).strip())
            for txt in claim_texts:
                norm = _norm_text(txt)
                if norm and not any(_norm_text(x["text"]) == norm for x in unverified_notes):
                    unverified_notes.append(
                        {
                            "text": txt,
                            "ts": ts,
                            "event_id": eid,
                            "source": source,
                            "agent": str(evt.get("agent", "unknown-agent")),
                            "device_id": dev_id,
                            "via_gateway": evt.get("via_gateway"),
                        }
                    )
            event_log_entries.append(evt)
            continue

        # Bi-temporal supersedes: retire matching active decisions BEFORE adding new ones
        for sup_text in evt.get("supersedes") or []:
            sup_clean = str(sup_text).strip()
            if not sup_clean:
                continue
            idx = _match_item_index(active_decisions, sup_clean)
            if idx is not None:
                retired = active_decisions.pop(idx)
                superseded_decisions.append(
                    {
                        "text": retired["text"],
                        "valid_from": retired["valid_from"],
                        "invalid_at": ts,
                        "superseded_by": eid,
                        "by_label": _event_provenance_label(evt),
                    }
                )
            else:
                # Preserve explicit historical supersedes record even if predating GENESIS
                if not any(_norm_text(s["text"]) == _norm_text(sup_clean) for s in superseded_decisions):
                    superseded_decisions.append(
                        {
                            "text": sup_clean,
                            "valid_from": "",
                            "invalid_at": ts,
                            "superseded_by": eid,
                            "by_label": _event_provenance_label(evt),
                        }
                    )

        # OR-Set decision add (upsert deduplicated)
        for dec_text in evt.get("decisions_add") or []:
            dec_clean = str(dec_text).strip()
            if not dec_clean:
                continue
            norm = _norm_text(dec_clean)
            if not any(_norm_text(d["text"]) == norm for d in active_decisions):
                active_decisions.append(
                    {
                        "text": dec_clean,
                        "valid_from": ts,
                        "event_id": eid,
                        "origin": origin,
                        "device_id": dev_id,
                        "detected_by": det_by,
                    }
                )

        # Completed steps remove from open_steps
        for done_text in evt.get("completed_steps") or []:
            idx = _match_item_index(open_steps, str(done_text))
            if idx is not None:
                open_steps.pop(idx)

        # Next steps add (deduplicated)
        for step_text in evt.get("next_steps_add") or []:
            step_clean = str(step_text).strip()
            if not step_clean:
                continue
            norm = _norm_text(step_clean)
            if not any(_norm_text(s["text"]) == norm for s in open_steps):
                open_steps.append(
                    {
                        "text": step_clean,
                        "valid_from": ts,
                        "event_id": eid,
                    }
                )

        # Per-device state isolation (LWW strictly within target device namespace)
        if evt.get("device_state") is not None:
            target_dev = evt.get("device_state_target") or dev_id
            if target_dev:
                target_dev = str(target_dev)
                prev_ds = device_states.get(target_dev)
                if prev_ds is None or parse_hlc(hlc) >= parse_hlc(str(prev_ds["hlc"])):
                    device_states[target_dev] = {
                        "device_id": target_dev,
                        "text": str(evt["device_state"]).strip(),
                        "ts": ts,
                        "hlc": hlc,
                        "agent": str(evt.get("agent", "unknown-agent")),
                        "role": str(evt.get("device_role", "")),
                        "fact_type": str(evt.get("fact_type", "state")),
                        "event_id": eid,
                        "origin": origin,
                        "detected_by": det_by,
                        "via_gateway": evt.get("via_gateway"),
                    }

        if op not in ("GENESIS", "CHECKPOINT"):
            event_log_entries.append(evt)

    # Global state & N-way conflict detection across maximal concurrent state-setting events
    state_events = [e for e in ordered if _is_global_state_event(e)]
    maximal_state_events: list[dict[str, Any]] = []
    for e in state_events:
        eid = str(e["event_id"])
        has_state_descendant = any(
            eid in ancestors.get(str(other["event_id"]), set())
            for other in state_events
            if str(other["event_id"]) != eid
        )
        if not has_state_descendant:
            maximal_state_events.append(e)

    maximal_state_events.sort(key=lambda e: (parse_hlc(str(e["hlc"])), str(e["event_id"])))

    conflicts: list[dict[str, Any]] = []
    has_conflict = False
    archived = False
    global_current_state = ""

    if len(maximal_state_events) == 1:
        winner = maximal_state_events[0]
        if winner.get("op") == "ARCHIVE":
            archived = True
            status = "archived"
            # Preserve latest non-None current_state across ancestors
            for e in reversed(ordered):
                if e.get("current_state") is not None:
                    global_current_state = str(e["current_state"]).strip()
                    break
        else:
            global_current_state = str(winner.get("current_state") or "").strip()
            if winner.get("status"):
                status = str(winner["status"])
    elif len(maximal_state_events) >= 2:
        # Check if branches genuinely diverge
        distinct_states: set[str] = set()
        has_archive_branch = False
        has_active_branch = False
        for e in maximal_state_events:
            if e.get("op") == "ARCHIVE":
                has_archive_branch = True
            else:
                has_active_branch = True
                distinct_states.add(_norm_text(str(e.get("current_state") or "")))

        if (has_archive_branch and has_active_branch) or len(distinct_states) > 1:
            has_conflict = True
            # Update-Wins rule when ARCHIVE races against an active UPSERT/HUMAN_EDIT
            archived = False if has_active_branch else True
            status = "conflict" if has_active_branch else "archived"
            for e in maximal_state_events:
                hlc = str(e["hlc"])
                conflicts.append(
                    {
                        "event_id": str(e["event_id"]),
                        "hlc": hlc,
                        "ts": str(e.get("ts") or hlc_to_iso_utc(hlc)),
                        "origin": str(e.get("origin", "engine")),
                        "device_id": e.get("device_id"),
                        "detected_by": e.get("detected_by"),
                        "detected_by_all": e.get("detected_by_all"),
                        "agent": str(e.get("agent", "unknown-agent")),
                        "op": str(e.get("op", "UPSERT")),
                        "status": str(e.get("status") or ("archived" if e.get("op") == "ARCHIVE" else "active")),
                        "current_state": str(e.get("current_state") or "").strip(),
                        "summary": str(e.get("summary") or "").strip(),
                    }
                )
            # Display latest active branch text below the warning callout (without discarding any branch)
            active_branches = [b for b in conflicts if b["op"] != "ARCHIVE" and b["current_state"]]
            if active_branches:
                global_current_state = active_branches[-1]["current_state"]
        else:
            # All concurrent branches agree on exact text -> converge silently
            last_branch = maximal_state_events[-1]
            global_current_state = str(last_branch.get("current_state") or "").strip()
            if has_archive_branch and not has_active_branch:
                archived = True
                status = "archived"
            elif last_branch.get("status"):
                status = str(last_branch["status"])

    # Sort latest non-empty status for non-state-only notes
    if not maximal_state_events:
        for e in reversed(ordered):
            if e.get("status"):
                status = str(e["status"])
                break

    if not global_current_state:
        global_current_state = summary

    if latest_event.get("origin") == "markdown-direct":
        updated_by = f"markdown-direct@{latest_event.get('detected_by') or 'unknown'}"
    else:
        updated_by = str(latest_event.get("agent") or "unknown-agent")
    updated_device = (
        f"origin:markdown-direct"
        if latest_event.get("origin") == "markdown-direct"
        else str(latest_event.get("device_id") or "-")
    )

    return {
        "project_id": project_id,
        "tier": tier,
        "title": title,
        "canonical_filename": canonical_filename,
        "status": status,
        "archived": archived,
        "archive_reason": archive_reason,
        "summary": summary,
        "current_state": global_current_state,
        "tags": tags,
        "related_files": related_files,
        "active_decisions": active_decisions,
        "superseded_decisions": superseded_decisions,
        "open_steps": open_steps,
        "device_states": dict(sorted(device_states.items())),
        "unverified_notes": unverified_notes,
        "event_log_entries": event_log_entries,
        "heads": heads,
        "max_hlc": max_hlc,
        "last_updated": hlc_to_date(max_hlc),
        "last_ts": hlc_to_iso_utc(max_hlc),
        "updated_by": updated_by,
        "updated_device": updated_device,
        "has_conflict": has_conflict,
        "conflicts": conflicts,
        "event_count": len(ordered),
    }

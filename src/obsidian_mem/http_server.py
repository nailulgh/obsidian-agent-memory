"""Zero-dependency HTTP Gateway: MCP over HTTP, OpenAPI 3.1 REST, CIDR Guard, Dual-Scope Auth, and Mini Resolve UI."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import tempfile
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import APP_NAME, __version__
from .core import MemoryStore
from .mcp_server import TOOLS, handle_request
from .voice import AUDIO_EXTENSIONS


DEFAULT_ALLOW_CIDRS: tuple[str, ...] = (
    "127.0.0.0/8",
    "::1/128",
    "100.64.0.0/10",
    "fd7a:115c:a1e0::/48",
    "172.16.0.0/12",
)
MAX_BODY_BYTES = 262_144  # 256 KB
MAX_VOICE_UPLOAD_BYTES = 104_857_600  # 100 MB
READ_ONLY_MCP_TOOLS = frozenset({"memory_status", "memory_router", "memory_search", "memory_read"})
WRITE_MCP_TOOLS = frozenset({"memory_save", "memory_resolve"})


def _sanitize_upload_filename(raw_name: str, kind: str) -> str:
    """Sanitize uploaded audio filename and ensure expected mem-/meet- prefix."""
    base = Path(raw_name or "").name.strip()
    if not base or ".." in raw_name or "/" in raw_name or "\\" in raw_name or "\x00" in raw_name:
        raise ValueError(f"Invalid upload filename: {raw_name!r}")
    ext = Path(base).suffix.lower()
    if ext not in AUDIO_EXTENSIONS:
        raise ValueError(f"Unsupported audio extension: {ext or '(none)'}")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(base).stem).strip("-._") or "recording"
    low_stem = stem.lower()
    if kind == "meeting":
        if not low_stem.startswith("meet-"):
            stem = f"meet-{stem}"
    else:
        if not low_stem.startswith("mem-"):
            stem = f"mem-{stem}"
    return f"{stem}{ext}"


def parse_networks(cidrs: list[str] | tuple[str, ...]) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    return [ipaddress.ip_network(c.strip(), strict=False) for c in cidrs if c.strip()]


def ip_allowed(addr: str, networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network]) -> bool:
    """Check whether client IP belongs to allowed CIDRs (unwrapping IPv4-mapped IPv6)."""
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in net for net in networks)


def _check_token(provided: str, expected: str | None) -> bool:
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def build_openapi_spec() -> dict[str, Any]:
    """Build OpenAPI 3.1.0 schema ready for 1-click import into Open WebUI or REST clients."""
    return {
        "openapi": "3.1.0",
        "info": {
            "title": APP_NAME,
            "version": __version__,
            "description": "Local-first multi-device Obsidian agent memory gateway (CIDR-guarded, dual-scope Bearer auth).",
        },
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
        "security": [{"bearerAuth": []}],
        "paths": {
            "/v1/status": {
                "get": {
                    "operationId": "memory_status",
                    "summary": "Vault, device identity, and conflict summary",
                    "responses": {"200": {"description": "Status JSON"}},
                }
            },
            "/v1/doctor": {
                "get": {
                    "operationId": "memory_doctor",
                    "summary": "Health check (unresolved conflicts, sync-conflicts, corrupt JSONL lines)",
                    "responses": {"200": {"description": "Doctor report JSON"}},
                }
            },
            "/v1/router": {
                "get": {
                    "operationId": "memory_router",
                    "summary": "Read [RUNTIME CONTEXT] and 00_MEMORY_ROUTER.md",
                    "responses": {"200": {"description": "Router text and runtime context"}},
                }
            },
            "/v1/search": {
                "get": {
                    "operationId": "memory_search",
                    "summary": "Search active memory zones with SQLite FTS5",
                    "parameters": [
                        {"name": "q", "in": "query", "required": True, "schema": {"type": "string"}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 8}},
                        {"name": "include_archive", "in": "query", "schema": {"type": "boolean", "default": False}},
                        {"name": "include_history", "in": "query", "schema": {"type": "boolean", "default": False}},
                        {"name": "device", "in": "query", "schema": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "Search hits with runtime context and trust levels"}},
                }
            },
            "/v1/notes/{identifier}": {
                "get": {
                    "operationId": "memory_read",
                    "summary": "Read a specific memory note by ID or filename stem",
                    "parameters": [
                        {"name": "identifier", "in": "path", "required": True, "schema": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "Note content, metadata, head_events, and conflicts"}},
                }
            },
            "/v1/save": {
                "post": {
                    "operationId": "memory_save",
                    "summary": "Save or update a memory note (requires WRITE token)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["project_id", "summary"],
                                    "properties": {
                                        "project_id": {"type": "string"},
                                        "title": {"type": "string"},
                                        "summary": {"type": "string"},
                                        "agent": {"type": "string", "default": "http-client"},
                                        "source": {"type": "string", "enum": ["user", "tool", "external", "web"], "default": "tool"},
                                        "current_state": {"type": "string"},
                                        "device_state": {"type": "string"},
                                        "fact_type": {"type": "string", "enum": ["decision", "state", "telemetry"], "default": "state"},
                                        "decisions": {"type": "array", "items": {"type": "string"}},
                                        "supersedes": {"type": "array", "items": {"type": "string"}},
                                        "next_steps": {"type": "array", "items": {"type": "string"}},
                                        "completed_steps": {"type": "array", "items": {"type": "string"}},
                                        "files_changed": {"type": "array", "items": {"type": "string"}},
                                        "status": {"type": "string", "default": "active"},
                                        "tier": {"type": "string", "enum": ["profile", "episodic", "semantic", "procedural"], "default": "episodic"},
                                        "base_event_id": {"type": "string"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Write result JSON"}},
                }
            },
            "/v1/resolve": {
                "post": {
                    "operationId": "memory_resolve",
                    "summary": "Resolve N-way concurrent conflict branches (requires WRITE token)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["project_id", "current_state"],
                                    "properties": {
                                        "project_id": {"type": "string"},
                                        "current_state": {"type": "string"},
                                        "summary": {"type": "string"},
                                        "decisions": {"type": "array", "items": {"type": "string"}},
                                        "supersedes": {"type": "array", "items": {"type": "string"}},
                                        "next_steps": {"type": "array", "items": {"type": "string"}},
                                        "completed_steps": {"type": "array", "items": {"type": "string"}},
                                        "status": {"type": "string", "default": "active"},
                                        "agent": {"type": "string", "default": "web-ui"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Resolve result JSON"}},
                }
            },
            "/v1/drafts": {
                "get": {
                    "operationId": "memory_list_drafts",
                    "summary": "List pending (or processed) isolated voice drafts",
                    "parameters": [
                        {"name": "include_processed", "in": "query", "schema": {"type": "boolean", "default": False}},
                    ],
                    "responses": {"200": {"description": "Drafts list JSON"}},
                }
            },
            "/v1/drafts/promote": {
                "post": {
                    "operationId": "memory_promote_draft",
                    "summary": "Promote a reviewed voice draft into active memory (requires WRITE token)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["draft_id", "project_id"],
                                    "properties": {
                                        "draft_id": {"type": "string"},
                                        "project_id": {"type": "string"},
                                        "summary": {"type": "string"},
                                        "current_state": {"type": "string"},
                                        "device_state": {"type": "string"},
                                        "edited_text": {"type": "string"},
                                        "decisions": {"type": "array", "items": {"type": "string"}},
                                        "next_steps": {"type": "array", "items": {"type": "string"}},
                                        "title": {"type": "string"},
                                        "tier": {"type": "string", "default": "episodic"},
                                        "agent": {"type": "string", "default": "voice-promote"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Promote result JSON"}},
                }
            },
            "/v1/voice/upload": {
                "post": {
                    "operationId": "memory_voice_upload",
                    "summary": "Stream an audio recording into the voice inbox (requires WRITE token, max 100 MB)",
                    "parameters": [
                        {"name": "filename", "in": "query", "required": True, "schema": {"type": "string"}},
                        {"name": "kind", "in": "query", "schema": {"type": "string", "enum": ["idea", "meeting"], "default": "idea"}},
                    ],
                    "responses": {"200": {"description": "Upload confirmation JSON"}},
                }
            },
        },
    }


MINI_UI_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Obsidian Agent Memory — Resolve UI &amp; Voice Drafts</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; margin: 0; padding: 16px; background: #0f1117; color: #e6e8ee; }
  main { max-width: 780px; margin: 0 auto; }
  h1 { font-size: 1.25rem; margin: 0 0 12px; }
  h2 { font-size: 1.05rem; margin: 18px 0 8px; }
  h3 { font-size: 0.98rem; margin: 0 0 8px; }
  .card { background: #181b25; border: 1px solid #2b3042; border-radius: 10px; padding: 14px; margin-bottom: 14px; }
  label { display: block; font-size: 0.85rem; color: #a7b0c8; margin: 8px 0 5px; }
  input, select, textarea, button { width: 100%; box-sizing: border-box; border-radius: 8px; border: 1px solid #32394e; background: #10131c; color: #e6e8ee; padding: 9px 10px; font: inherit; }
  textarea { min-height: 92px; resize: vertical; }
  button { background: #5a67f2; border: 0; font-weight: 600; cursor: pointer; margin-top: 8px; }
  button.secondary { background: #262c3f; margin-top: 6px; }
  button.danger { background: #6f2b37; margin-top: 6px; }
  .row { display: flex; gap: 8px; }
  .row > * { flex: 1; }
  .ok { color: #5ce1a6; } .warn { color: #ffbe5c; } .err { color: #ff6b78; }
  .branch { border-left: 3px solid #ffbe5c; padding: 8px 10px; margin: 8px 0; background: #131620; border-radius: 4px; font-size: 0.9rem; }
  .meta { font-size: 0.78rem; color: #95a0bc; margin-bottom: 4px; }
  details { margin-top: 8px; }
  summary { cursor: pointer; font-size: 0.85rem; color: #ffbe5c; }
  code { background: #10131c; padding: 1px 4px; border-radius: 4px; }
</style>
</head>
<body>
<main>
  <h1>Obsidian Agent Memory — Resolve UI &amp; Voice Drafts</h1>
  <div class="card">
    <label for="tok">Bearer Token (READ or WRITE, stored in sessionStorage only)</label>
    <input id="tok" type="password" placeholder="Paste gateway token">
    <button onclick="refreshAll()">Check Status, Conflicts &amp; Voice Drafts</button>
    <div id="msg" class="meta" style="margin-top:8px;"></div>
  </div>

  <div id="statusBox" class="card" style="display:none;"></div>
  <div id="conflictsBox"></div>

  <div class="card">
    <h2>Voice Upload</h2>
    <div class="meta">Upload audio directly to the server inbox (requires WRITE token, max 100 MB).</div>
    <label for="vfile">Audio file (.m4a, .opus, .ogg, .wav, .mp3, .webm, .flac)</label>
    <input id="vfile" type="file" accept="audio/*,.m4a,.opus,.ogg,.wav,.mp3,.webm,.flac">
    <label for="vkind">Recording type</label>
    <select id="vkind">
      <option value="idea">Idea Memo (mem- prefix)</option>
      <option value="meeting">Meeting Recording (meet- prefix)</option>
    </select>
    <button onclick="uploadVoice()">Upload Recording</button>
    <div id="uploadMsg" class="meta" style="margin-top:8px;"></div>
  </div>

  <div id="draftsSection" style="display:none;">
    <h2>Voice Drafts (<span id="draftCount">0</span>)</h2>
    <datalist id="projectList"></datalist>
    <div id="draftsBox"></div>
  </div>
</main>
<script>
const tokInput = document.getElementById('tok');
tokInput.value = sessionStorage.getItem('oam_token') || '';
function hdrs(jsonContent = true) {
  const t = tokInput.value.trim();
  sessionStorage.setItem('oam_token', t);
  const h = { 'Authorization': 'Bearer ' + t, 'X-Client-Device': 'web-resolve-ui' };
  if (jsonContent) h['Content-Type'] = 'application/json';
  return h;
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
async function refreshAll() {
  await loadDoctor();
  await loadDrafts();
}
async function loadDoctor() {
  const msg = document.getElementById('msg');
  const box = document.getElementById('statusBox');
  const cbox = document.getElementById('conflictsBox');
  msg.textContent = 'Checking...';
  cbox.innerHTML = '';
  try {
    const r = await fetch('/v1/doctor', { headers: hdrs() });
    const d = await r.json();
    if (!r.ok) { msg.innerHTML = '<span class="err">HTTP ' + r.status + ': ' + esc(d.error || 'Denied') + '</span>'; return; }
    msg.textContent = '';
    box.style.display = 'block';
    const dw = d.dead_wikilinks || [];
    const dwHtml = dw.length
      ? '<details><summary>Advisory: ' + dw.length + ' dead wikilink(s) in active notes</summary><ul>'
        + dw.map(x => '<li><code>' + esc(x.file) + ':' + esc(x.line) + '</code> &rarr; <code>' + esc(x.raw) + '</code></li>').join('')
        + '</ul></details>'
      : '<div class="meta">Dead wikilinks (active notes): 0.</div>';
    box.innerHTML = '<div>Status: <strong class="' + (d.ok ? 'ok' : 'warn') + '">' + (d.ok ? 'HEALTHY' : 'ATTENTION NEEDED') + '</strong> · Host: <code>' + esc(d.device_identity?.device_id) + '</code> · v' + esc(d.version) + ' · Pending drafts: <strong>' + esc(d.pending_voice_drafts || 0) + '</strong></div>'
      + (d.issues?.length ? '<ul>' + d.issues.map(i => '<li class="warn">' + esc(i) + '</li>').join('') + '</ul>' : '<div class="meta">Zero unresolved conflicts or corrupt lines.</div>')
      + dwHtml;
    for (const pid of (d.unresolved_conflicts || [])) {
      const nr = await fetch('/v1/notes/' + encodeURIComponent(pid), { headers: hdrs() });
      if (!nr.ok) continue;
      const nd = await nr.json();
      const card = document.createElement('div');
      card.className = 'card';
      let html = '<h3>Conflict: <code>' + esc(pid) + '</code></h3>';
      (nd.conflicts || []).forEach((b, i) => {
        const who = b.origin === 'markdown-direct' ? 'origin:markdown-direct (detected_by:' + (b.detected_by || 'unknown') + ')' : 'device:' + (b.device_id || 'unknown');
        const txt = b.op === 'ARCHIVE' ? '[requested ARCHIVE]' : (b.current_state || b.summary || '');
        html += '<div class="branch"><div class="meta">#' + (i + 1) + ' · ' + esc(who) + ' · ' + esc(b.ts) + ' · agent:' + esc(b.agent) + '</div><div>' + esc(txt) + '</div></div>';
      });
      const lbl = document.createElement('label'); lbl.textContent = 'Merged authoritative global state:';
      const ta = document.createElement('textarea');
      const btn = document.createElement('button'); btn.textContent = 'Resolve & Octopus Merge';
      const rm = document.createElement('div'); rm.className = 'meta';
      btn.onclick = () => resolveConflict(pid, ta, rm);
      card.innerHTML = html;
      card.appendChild(lbl); card.appendChild(ta); card.appendChild(btn); card.appendChild(rm);
      cbox.appendChild(card);
    }
  } catch (e) {
    msg.innerHTML = '<span class="err">' + esc(e.message) + '</span>';
  }
}
async function resolveConflict(pid, ta, rm) {
  const txt = ta.value.trim();
  if (!txt) { rm.innerHTML = '<span class="warn">Enter merged global state first.</span>'; return; }
  const r = await fetch('/v1/resolve', { method: 'POST', headers: hdrs(), body: JSON.stringify({ project_id: pid, current_state: txt, agent: 'web-ui' }) });
  const d = await r.json();
  if (!r.ok) { rm.innerHTML = '<span class="err">HTTP ' + r.status + ': ' + esc(d.error || 'Failed') + '</span>'; return; }
  rm.innerHTML = '<span class="ok">Resolved!</span>';
  setTimeout(refreshAll, 400);
}
async function uploadVoice() {
  const fi = document.getElementById('vfile');
  const kind = document.getElementById('vkind').value;
  const um = document.getElementById('uploadMsg');
  if (!fi.files || !fi.files.length) { um.innerHTML = '<span class="warn">Choose an audio file first.</span>'; return; }
  const f = fi.files[0];
  um.textContent = 'Uploading ' + f.name + '...';
  try {
    const url = '/v1/voice/upload?filename=' + encodeURIComponent(f.name) + '&kind=' + encodeURIComponent(kind);
    const r = await fetch(url, { method: 'POST', headers: hdrs(false), body: f });
    const d = await r.json();
    if (!r.ok) { um.innerHTML = '<span class="err">HTTP ' + r.status + ': ' + esc(d.error || 'Upload failed') + '</span>'; return; }
    um.innerHTML = '<span class="ok">Uploaded as <code>' + esc(d.filename) + '</code> (' + esc(d.bytes) + ' bytes). Worker will transcribe shortly.</span>';
    fi.value = '';
  } catch (e) {
    um.innerHTML = '<span class="err">' + esc(e.message) + '</span>';
  }
}
async function loadDrafts() {
  const sec = document.getElementById('draftsSection');
  const box = document.getElementById('draftsBox');
  const cnt = document.getElementById('draftCount');
  box.innerHTML = '';
  try {
    const r = await fetch('/v1/drafts', { headers: hdrs() });
    if (!r.ok) return;
    const d = await r.json();
    const drafts = d.drafts || [];
    sec.style.display = 'block';
    cnt.textContent = String(drafts.length);
    if (!drafts.length) {
      box.innerHTML = '<div class="card meta">No pending voice drafts.</div>';
      return;
    }
    drafts.forEach(dr => {
      const card = document.createElement('div');
      card.className = 'card';
      const head = document.createElement('div');
      const pCount = (dr.participants || []).length;
      const gapSec = Number(dr.estimated_gap_sec || 0);
      const gapHint = (dr.complementary_audio && gapSec > 60)
        ? '<div class="meta warn">Complementary audio: <code>' + esc(dr.complementary_audio) + '</code> (~' + Math.round(gapSec / 60) + ' min gap)</div>'
        : '';
      head.innerHTML = '<h3><code>' + esc(dr.draft_id) + '</code> <span class="meta">[' + esc(dr.kind) + ' · ' + esc(dr.source || 'voice-draft') + ']</span></h3>'
        + '<div class="meta">Source: <code>' + esc(dr.audio_file) + '</code> · ' + esc(dr.duration_sec) + 's' + (pCount ? ' · ' + pCount + ' participants' : '') + ' · Model: ' + esc(dr.stt_model || dr.stt_backend) + (dr.secrets_redacted ? ' · Secrets redacted: ' + esc(dr.secrets_redacted) : '') + '</div>'
        + gapHint;
      const lTxt = document.createElement('label'); lTxt.textContent = 'Transcript / edited text:';
      const ta = document.createElement('textarea'); ta.value = dr.transcript || '';
      const lPid = document.createElement('label'); lPid.textContent = 'Target project_id:';
      const pidIn = document.createElement('input'); pidIn.placeholder = 'e.g. project-alpha'; pidIn.setAttribute('list', 'projectList');
      const lDec = document.createElement('label'); lDec.textContent = 'Optional decisions (one per line):';
      const decTa = document.createElement('textarea'); decTa.style.minHeight = '54px';
      const row = document.createElement('div'); row.className = 'row';
      const bApp = document.createElement('button'); bApp.textContent = 'Approve & Save to Memory';
      const bDel = document.createElement('button'); bDel.textContent = 'Discard'; bDel.className = 'danger';
      const stMsg = document.createElement('div'); stMsg.className = 'meta';
      bApp.onclick = () => promoteDraft(dr.draft_id, pidIn, ta, decTa, stMsg);
      bDel.onclick = () => discardDraft(dr.draft_id, stMsg);
      row.appendChild(bApp); row.appendChild(bDel);
      card.appendChild(head); card.appendChild(lTxt); card.appendChild(ta);
      card.appendChild(lPid); card.appendChild(pidIn); card.appendChild(lDec); card.appendChild(decTa);
      card.appendChild(row); card.appendChild(stMsg);
      box.appendChild(card);
    });
  } catch (e) {
    box.innerHTML = '<div class="card err">' + esc(e.message) + '</div>';
  }
}
async function promoteDraft(draftId, pidIn, ta, decTa, stMsg) {
  const pid = pidIn.value.trim();
  if (!pid) { stMsg.innerHTML = '<span class="warn">Enter target project_id first.</span>'; return; }
  const decisions = decTa.value.split('\\n').map(s => s.trim()).filter(Boolean);
  const r = await fetch('/v1/drafts/promote', {
    method: 'POST', headers: hdrs(),
    body: JSON.stringify({ draft_id: draftId, project_id: pid, edited_text: ta.value.trim(), decisions, agent: 'web-ui' }),
  });
  const d = await r.json();
  if (!r.ok) { stMsg.innerHTML = '<span class="err">HTTP ' + r.status + ': ' + esc(d.error || 'Failed') + '</span>'; return; }
  stMsg.innerHTML = '<span class="ok">Promoted into ' + esc(pid) + '!</span>';
  setTimeout(refreshAll, 400);
}
async function discardDraft(draftId, stMsg) {
  const r = await fetch('/v1/drafts/' + encodeURIComponent(draftId), { method: 'DELETE', headers: hdrs() });
  const d = await r.json();
  if (!r.ok) { stMsg.innerHTML = '<span class="err">HTTP ' + r.status + ': ' + esc(d.error || 'Failed') + '</span>'; return; }
  stMsg.innerHTML = '<span class="ok">Discarded.</span>';
  setTimeout(refreshAll, 300);
}
if (tokInput.value) refreshAll();
</script>
</body>
</html>
"""


class MemoryGatewayServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: MemoryStore,
        *,
        read_token: str | None,
        write_token: str | None,
        allow_cidrs: list[str] | tuple[str, ...] = DEFAULT_ALLOW_CIDRS,
        allow_archive: bool = False,
        allow_insecure_no_auth: bool = False,
        voice_dir: Path | str | None = None,
    ):
        if not allow_insecure_no_auth and not read_token and not write_token:
            raise ValueError(
                "Refusing to start HTTP gateway without OBSIDIAN_MEM_READ_TOKEN or OBSIDIAN_MEM_WRITE_TOKEN."
            )
        self.store = store
        self.read_token = read_token
        self.write_token = write_token
        self.allowed_networks = parse_networks(allow_cidrs)
        self.allow_archive = allow_archive
        self.allow_insecure_no_auth = allow_insecure_no_auth
        if voice_dir:
            self.voice_dir = Path(voice_dir).expanduser()
        elif os.environ.get("OBSIDIAN_MEM_VOICE_DIR"):
            self.voice_dir = Path(os.environ["OBSIDIAN_MEM_VOICE_DIR"]).expanduser()
        else:
            self.voice_dir = store.vault_path / "Rekaman_Suara"
        self.store_lock = threading.Lock()
        super().__init__(server_address, MemoryGatewayHandler)


class MemoryGatewayHandler(BaseHTTPRequestHandler):
    server: MemoryGatewayServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Never log Authorization headers or request bodies.
        return

    def _send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, code: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_cidr(self) -> bool:
        client_ip = self.client_address[0]
        if not ip_allowed(client_ip, self.server.allowed_networks):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"Client IP not allowed: {client_ip}"})
            return False
        return True

    def _auth_scope(self) -> str | None:
        if self.server.allow_insecure_no_auth:
            return "write"
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        token = auth[7:].strip()
        if _check_token(token, self.server.write_token):
            return "write"
        if _check_token(token, self.server.read_token):
            return "read"
        return None

    def _require_scope(self, needed: str) -> str | None:
        scope = self._auth_scope()
        if scope is None:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Missing or invalid Bearer token"})
            return None
        if needed == "write" and scope != "write":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "WRITE token required for this operation"})
            return None
        return scope

    def _read_json_body(self) -> dict[str, Any] | None:
        cl_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(cl_raw)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
            return None
        if length > MAX_BODY_BYTES:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": f"Payload exceeds {MAX_BODY_BYTES} bytes"})
            return None
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if len(raw) > MAX_BODY_BYTES:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": f"Payload exceeds {MAX_BODY_BYTES} bytes"})
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
            return None
        if not isinstance(parsed, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected JSON object"})
            return None
        return parsed

    def _client_device(self) -> str | None:
        val = (self.headers.get("X-Client-Device") or "").strip()
        return val or None

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_cidr():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/healthz":
            self._send_json(HTTPStatus.OK, {"ok": True, "version": __version__})
            return
        if path == "/ui":
            self._send_html(HTTPStatus.OK, MINI_UI_HTML)
            return

        if not self._require_scope("read"):
            return

        if path == "/openapi.json":
            self._send_json(HTTPStatus.OK, build_openapi_spec())
            return

        try:
            with self.server.store_lock:
                if path == "/v1/status":
                    data = self.server.store.status()
                    data["version"] = __version__
                    self._send_json(HTTPStatus.OK, data)
                    return
                if path == "/v1/doctor":
                    inc_arch = (qs.get("include_archive") or ["false"])[0].lower() == "true"
                    report = self.server.store.doctor(include_archive=inc_arch)
                    report["version"] = __version__
                    self._send_json(HTTPStatus.OK, report)
                    return
                if path == "/v1/drafts":
                    inc_proc = (qs.get("include_processed") or ["false"])[0].lower() == "true"
                    drafts = self.server.store.list_drafts(include_processed=inc_proc)
                    self._send_json(HTTPStatus.OK, {"drafts": drafts, "count": len(drafts)})
                    return
                if path.startswith("/v1/drafts/"):
                    draft_id = urllib.parse.unquote(path[len("/v1/drafts/") :]).strip()
                    if not draft_id:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing draft_id"})
                        return
                    self._send_json(HTTPStatus.OK, self.server.store.read_draft(draft_id))
                    return
                if path == "/v1/router":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "runtime_context": self.server.store.format_runtime_context(),
                            "router": self.server.store.read_router(),
                        },
                    )
                    return
                if path == "/v1/search":
                    query = (qs.get("q") or [""])[0]
                    limit = int((qs.get("limit") or ["8"])[0])
                    inc_arch = (qs.get("include_archive") or ["false"])[0].lower() == "true"
                    inc_hist = (qs.get("include_history") or ["false"])[0].lower() == "true"
                    dev_filter = (qs.get("device") or [None])[0]
                    hits = self.server.store.search(
                        query,
                        limit=max(1, min(limit, 50)),
                        include_archive=inc_arch,
                        include_history=inc_hist,
                        device_filter=dev_filter,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "runtime_context": self.server.store.format_runtime_context(),
                            "results": hits,
                        },
                    )
                    return
                if path.startswith("/v1/notes/"):
                    ident = urllib.parse.unquote(path[len("/v1/notes/") :]).strip()
                    if not ident:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing note identifier"})
                        return
                    self._send_json(HTTPStatus.OK, self.server.store.read(ident))
                    return
        except FileNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            return
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_cidr():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/mcp":
            scope = self._require_scope("read")
            if not scope:
                return
            body = self._read_json_body()
            if body is None:
                return
            method = str(body.get("method", ""))
            params = body.get("params") or {}
            if method == "tools/call":
                tool_name = str(params.get("name", ""))
                if tool_name == "memory_archive" and not self.server.allow_archive:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {
                            "jsonrpc": "2.0",
                            "id": body.get("id"),
                            "result": {
                                "content": [{"type": "text", "text": "memory_archive is disabled over HTTP by default."}],
                                "isError": True,
                            },
                        },
                    )
                    return
                if tool_name in WRITE_MCP_TOOLS and scope != "write":
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "WRITE token required for this MCP tool"})
                    return
                if tool_name in ("memory_save", "memory_resolve"):
                    cdev = self._client_device()
                    if cdev:
                        args = dict(params.get("arguments") or {})
                        args.setdefault("client_device", cdev)
                        args.setdefault("via_gateway", self.server.store.device_id)
                        body = dict(body)
                        body["params"] = dict(params, arguments=args)
            elif method == "tools/list":
                tools_out = [t for t in TOOLS if self.server.allow_archive or t["name"] != "memory_archive"]
                self._send_json(HTTPStatus.OK, {"jsonrpc": "2.0", "id": body.get("id"), "result": {"tools": tools_out}})
                return

            with self.server.store_lock:
                resp = handle_request(self.server.store, body)
            if resp is None:
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return
            self._send_json(HTTPStatus.OK, resp)
            return

        if path == "/v1/save":
            if not self._require_scope("write"):
                return
            body = self._read_json_body()
            if body is None:
                return
            if "project_id" not in body or "summary" not in body:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "project_id and summary are required"})
                return
            cdev = self._client_device()
            try:
                with self.server.store_lock:
                    res = self.server.store.save(
                        project_id=str(body["project_id"]),
                        title=body.get("title"),
                        summary=str(body["summary"]),
                        agent=str(body.get("agent", "http-client")),
                        source=str(body.get("source", "tool")),
                        current_state=body.get("current_state"),
                        device_state=body.get("device_state"),
                        fact_type=str(body.get("fact_type", "state")),
                        decisions=body.get("decisions"),
                        supersedes=body.get("supersedes"),
                        next_steps=body.get("next_steps"),
                        completed_steps=body.get("completed_steps"),
                        files_changed=body.get("files_changed"),
                        status=str(body.get("status", "active")),
                        tier=str(body.get("tier", "episodic")),
                        tags=body.get("tags"),
                        base_event_id=body.get("base_event_id"),
                        client_device=cdev,
                        via_gateway=self.server.store.device_id if cdev else None,
                    )
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/v1/resolve":
            if not self._require_scope("write"):
                return
            body = self._read_json_body()
            if body is None:
                return
            if "project_id" not in body or "current_state" not in body:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "project_id and current_state are required"})
                return
            cdev = self._client_device()
            try:
                with self.server.store_lock:
                    res = self.server.store.resolve(
                        project_id=str(body["project_id"]),
                        current_state=str(body["current_state"]),
                        summary=body.get("summary"),
                        decisions=body.get("decisions"),
                        supersedes=body.get("supersedes"),
                        next_steps=body.get("next_steps"),
                        completed_steps=body.get("completed_steps"),
                        status=str(body.get("status", "active")),
                        agent=str(body.get("agent", "web-ui")),
                        client_device=cdev,
                        via_gateway=self.server.store.device_id if cdev else None,
                    )
                self._send_json(HTTPStatus.OK, res)
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/v1/voice/upload":
            if not self._require_scope("write"):
                return
            qs = urllib.parse.parse_qs(parsed.query)
            raw_fname = (qs.get("filename") or [""])[0]
            kind = (qs.get("kind") or ["idea"])[0].strip().lower()
            if kind not in ("idea", "meeting"):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "kind must be 'idea' or 'meeting'"})
                return
            try:
                safe_name = _sanitize_upload_filename(raw_fname, kind)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            cl_raw = self.headers.get("Content-Length", "")
            try:
                length = int(cl_raw)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Valid Content-Length header required"})
                return
            if length <= 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Empty audio upload"})
                return
            if length > MAX_VOICE_UPLOAD_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"Audio exceeds {MAX_VOICE_UPLOAD_BYTES} bytes"},
                )
                return
            inbox = self.server.voice_dir
            inbox.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".upload.", dir=str(inbox))
            hasher = hashlib.sha256()
            received = 0
            try:
                with os.fdopen(fd, "wb") as out_f:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(65_536, remaining))
                        if not chunk:
                            break
                        out_f.write(chunk)
                        hasher.update(chunk)
                        received += len(chunk)
                        remaining -= len(chunk)
                    out_f.flush()
                    os.fsync(out_f.fileno())
                if received != length:
                    raise OSError(f"Incomplete upload: received {received} of {length} bytes")
                digest = hasher.hexdigest()
                dest = inbox / safe_name
                if dest.exists():
                    dest = inbox / f"{Path(safe_name).stem}-{digest[:8]}{Path(safe_name).suffix}"
                os.chmod(tmp_name, 0o644)
                os.replace(tmp_name, dest)
            except Exception as exc:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "saved": True,
                    "filename": dest.name,
                    "bytes": received,
                    "kind": kind,
                    "sha256": digest,
                },
            )
            return

        if path == "/v1/drafts/promote":
            if not self._require_scope("write"):
                return
            body = self._read_json_body()
            if body is None:
                return
            if "draft_id" not in body or "project_id" not in body:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "draft_id and project_id are required"})
                return
            cdev = self._client_device()
            try:
                with self.server.store_lock:
                    res = self.server.store.promote_draft(
                        str(body["draft_id"]),
                        project_id=str(body["project_id"]),
                        summary=body.get("summary"),
                        current_state=body.get("current_state"),
                        device_state=body.get("device_state"),
                        decisions=body.get("decisions"),
                        next_steps=body.get("next_steps"),
                        title=body.get("title"),
                        tier=str(body.get("tier", "episodic")),
                        edited_text=body.get("edited_text"),
                        agent=str(body.get("agent", "voice-promote")),
                        client_device=cdev,
                        via_gateway=self.server.store.device_id if cdev else None,
                    )
                self._send_json(HTTPStatus.OK, res)
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._check_cidr():
            return
        if not self._require_scope("write"):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/v1/drafts/"):
            draft_id = urllib.parse.unquote(path[len("/v1/drafts/") :]).strip()
            if not draft_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing draft_id"})
                return
            try:
                with self.server.store_lock:
                    res = self.server.store.delete_draft(draft_id)
                self._send_json(HTTPStatus.OK, res)
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})


def serve_http(
    *,
    host: str = "0.0.0.0",
    port: int = 8787,
    vault_path: str | None = None,
    memory_subdir: str | None = None,
    allow_cidrs: list[str] | tuple[str, ...] = DEFAULT_ALLOW_CIDRS,
    allow_archive: bool = False,
    allow_insecure_no_auth: bool = False,
    voice_dir: str | None = None,
) -> int:
    store = MemoryStore(vault_path=vault_path, memory_subdir=memory_subdir)
    read_token = os.environ.get("OBSIDIAN_MEM_READ_TOKEN") or None
    write_token = os.environ.get("OBSIDIAN_MEM_WRITE_TOKEN") or None
    server = MemoryGatewayServer(
        (host, port),
        store,
        read_token=read_token,
        write_token=write_token,
        allow_cidrs=allow_cidrs,
        allow_archive=allow_archive,
        allow_insecure_no_auth=allow_insecure_no_auth,
        voice_dir=voice_dir,
    )
    print(f"obsidian-mem gateway v{__version__} listening on http://{host}:{port} (device={store.device_id})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
